"""Private, model-free stages. Only selected paper fingerprints and display order leave the vault."""
import argparse
from collections import defaultdict
import hashlib
import json
import math
import os
from pathlib import Path
import secrets

from ledger import read_ledger, reconcile_batch
from paper_identity import paper_key, triage_key
from private_store import FeedbackStore, active, identity, json_bytes, open_bytes, seal
from review_inputs import fingerprint


DIMENSIONS = {
    "triage": {"biochemClarity", "kernelReadiness", "userDemand", "maintenanceSafety"},
    "digest": {"novelty", "rigor", "labRelevance", "actionability"},
}


def aggregate(root, recipient):
    store = FeedbackStore(root)
    if str(store.key.to_public()) == recipient:
        raise ValueError("Distinct keys required")
    totals = defaultdict(list)
    for record in active(store.read()):
        name = (record.get("journal") or "").strip().casefold()
        if name:
            totals[name].append(1 if record["action"] == "approve" else -1)
    # Shrink small samples, exclude individual decisions, never process reasons.
    signal = {name: sum(votes) / (len(votes) + 4) for name, votes in totals.items() if len(votes) >= 3}
    return seal(json_bytes(signal), recipient)


def number(value, low, high):
    if type(value) not in (float, int) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError("Invalid numeric setting")
    return value


def policy(data):
    if not isinstance(data, dict) or set(data) - {"topics", "journals", "history_weight", "exploration_ratio",
                                                  "pool_size", "triage", "digest"}:
        raise ValueError("Unknown preference")
    for field in ("topics", "journals"):
        for term, weight in data.get(field, {}).items():
            if not term.strip() or len(term) > 200:
                raise ValueError("Invalid term")
            number(weight, -1, 1)
    for name, dimensions in DIMENSIONS.items():
        if name in data:
            weights = data[name]
            if set(weights) != dimensions or not sum(number(v, 0, 100) for v in weights.values()):
                raise ValueError("Invalid rubric")
    number(data.get("history_weight", 0.5), 0, 1)
    number(data.get("exploration_ratio", 0.15), 0, 1)
    if type(data.get("pool_size", 1)) is not int or data.get("pool_size", 1) < 1:
        raise ValueError("Invalid pool size")
    return data


def affinity(row, config, signal):
    journal = (row.get("journal") or "").strip().casefold()
    text = " ".join((row.get("title") or "", row.get("abstract") or "")).casefold()
    score = config.get("history_weight", 0.5) * signal.get(journal, 0)
    score += sum(w for k, w in config.get("journals", {}).items() if k.strip().casefold() == journal)
    score += sum(w for k, w in config.get("topics", {}).items() if k.strip().casefold() in text)
    return max(-1, min(1, score))


def eligible(root, channel, force):
    base = root / ("digests" if channel == "digest" else "triage")
    source = base / "lab_weekly_literature_digest_input.jsonl"
    if channel == "triage" or not source.exists():
        source = root / "candidates/latest.jsonl"
    if not source.exists():
        return b"", []
    raw = source.read_bytes()
    batch = [json.loads(line) for line in raw.splitlines() if line.strip()]
    reviewed = read_ledger(base / "reviewed_papers.json")
    if channel == "triage":
        return raw, [r for r in batch if force or not reviewed.get(
            triage_key(r.get("doi"), r.get("title")), {}).get("stage2a_reviewed")]
    pending = read_ledger(base / "pending_queue.json")
    blocked = read_ledger(base / "quarantined_papers.json")
    for row in batch:
        row.pop("_paper_key", None)
    reconcile_batch(batch, pending, reviewed, blocked, force=force)
    for row in batch:
        key = row.get("_paper_key") or paper_key(row.get("doi"), row.get("title"), row.get("pmid"))
        pending.setdefault(key, row)
    return raw, [r for k, r in pending.items() if k not in blocked and
                 (force or not reviewed.get(k, {}).get("reviewed"))]


def select(root, channel, force, limit, config, signal):
    raw, rows = eligible(root, channel, force)
    count = min(len(rows), limit, config.get("pool_size", limit))
    if limit <= 0:
        raise ValueError("Invalid candidate limit")
    rows.sort(key=lambda r: affinity(r, config, signal), reverse=True)
    keep = count - int(count * config.get("exploration_ratio", 0.15))
    chosen = rows[:keep] + secrets.SystemRandom().sample(rows[keep:], count - keep)
    # No score, order, journal history or keyword lists in the manifest.
    return {"source": hashlib.sha256(raw).hexdigest(), "ids": sorted(fingerprint(r) for r in chosen)}


def rank(folder, channel, config, signal):
    pitches = {p["pitchId"]: p for p in json.loads((folder / "01_pitches.json").read_bytes())}
    verdicts = json.loads((folder / "04_verdict.json").read_bytes())
    weights = config.get(channel)

    def priority(v):
        p = pitches[v["pitchId"]]
        row = {"title": p["title"], "journal": p["sourceApiRef"].get("journal")}
        value = number(v["finalScore"], 1, 5)
        if weights:
            value = sum(number(v["rubric"][k], 1, 5) * w for k, w in weights.items()) / sum(weights.values())
        # Keep the same decision groups and tie-breakers as both public renderers.
        decision = v.get("decision")
        group = (int(decision == "shortlisted") if channel == "triage" else
                 {"must_read": 3, "recommended": 2, "skim": 1}.get(decision, 0))
        rubric_total = sum(v.get("rubric", {}).get(k, 0) for k in DIMENSIONS[channel])
        return group, value + affinity(row, config, signal), int(v.get("venueConfidence") or 0), rubric_total

    return [v["pitchId"] for v in sorted(verdicts, key=priority, reverse=True)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("aggregate", "select", "rank"))
    parser.add_argument("channel", choices=tuple(DIMENSIONS))
    args = parser.parse_args()
    if os.getenv("MEMORY_ADJUSTMENT_ENABLED", "").lower() != "true":
        raise ValueError("Adjustment disabled")
    if args.phase == "aggregate":
        Path("signal.age").write_bytes(aggregate(Path("repo-data"), os.environ["PREFERENCE_PUBLIC_KEY"].strip()))
        return
    key = identity("PREFERENCE_PRIVATE_KEY")
    signal = json.loads(open_bytes(Path("sealed/signal.age").read_bytes(), key))
    config_path = Path(__file__).resolve().parents[1] / "config/preferences.json.age"
    if config_path.is_symlink():
        raise ValueError("Unsafe policy path")
    config = policy(json.loads(open_bytes(config_path.read_bytes(), key)) if config_path.exists() else {})
    if args.phase == "select":
        result = select(Path("repo-data"), args.channel, os.getenv("FORCE") == "true",
                        int(os.getenv("LIMIT", "100")), config, signal)
    else:
        folders = [p.parent for p in Path("incoming").rglob("04_verdict.json")]
        if len(folders) != 1:
            raise ValueError("Expected one report")
        result = rank(folders[0], args.channel, config, signal)
    Path(args.phase + ".json").write_bytes(json_bytes(result))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("Private adjustment failed. Check vault setup, profile and input consistency.") from None
