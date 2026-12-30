"""Public data boundary shared by the two literature reviews. No vault access."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile


FIELDS = ("candidateId", "title", "journal", "pub_date", "doi", "url", "sources",
          "pmid", "pmcid", "oa_fulltext_xml_url", "paper_keywords", "abstract", "abstractSourceType")


def public_candidate(row):
    return {key: row[key] for key in FIELDS if key in row}


def fingerprint(row):
    value = json.dumps([row.get("doi") or "", row.get("title") or ""], ensure_ascii=False)
    return hashlib.sha256(value.encode()).hexdigest()


def selected(rows, manifest, source):
    if not manifest:
        return rows
    data = json.loads(Path(manifest).read_text("utf8"))
    if data["source"] != hashlib.sha256(source.read_bytes()).hexdigest():
        raise ValueError("Selection belongs to another batch")
    ids = set(data["ids"])
    result = [row for row in rows if fingerprint(row) in ids]
    if {fingerprint(row) for row in result} != ids:
        raise ValueError("Selection does not match eligible papers")
    secrets.SystemRandom().shuffle(result)
    for n, row in enumerate(result, 1):
        if "candidateId" in row:
            row["candidateId"] = f"cand_{n:03d}"
    return result


def report_order(folder, default_order):
    path = folder / "display_order.json"
    if not path.exists():
        return default_order
    order = json.loads(path.read_text("utf8"))
    by_id = {v["pitchId"]: v for v in default_order}
    if not isinstance(order, list) or len(order) != len(default_order) or set(order) != set(by_id):
        raise ValueError("Invalid report ordering")
    return [by_id[pid] for pid in order]


def allowed(channel, path):
    if channel == "vendor":
        return path in {"registry/items.json", "registry/events.jsonl", "candidates/vendor_new.jsonl"}
    if path in {"candidates/latest.jsonl", "candidates/published_run.txt"}:
        return True
    if channel == "triage":
        return path in {"triage/last_triaged_sha256.txt", "triage/reviewed_papers.json"}
    return path in {
        "digests/last_digested_sha256.txt", "digests/reviewed_papers.json",
        "digests/pending_queue.json", "digests/quarantined_papers.json",
        "digests/lab_weekly_literature_digest_input.jsonl",
        "digests/lab_weekly_literature_digest_run_id.txt",
    } or bool(re.fullmatch(r"digests/[A-Za-z0-9_-]+/(?:delivery_status\.json|digest\.md)", path))


def checkout(channel, dest, repo):
    """Export only regular allowlisted files. No data branch .git in the model workspace."""
    dest.mkdir()
    exists = subprocess.run(["git", "ls-remote", "--exit-code", "--heads", repo,
                             "data/harvester"], stdout=subprocess.DEVNULL)
    if exists.returncode == 2 and (channel == "vendor" or os.getenv("GITHUB_EVENT_NAME") == "workflow_run"):
        return
    exists.check_returncode()
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["git", "clone", "--filter=blob:none", "--depth=1", "--single-branch",
                        "--no-checkout", "--branch", "data/harvester", repo, tmp], check=True)
        entries = subprocess.check_output(["git", "ls-tree", "-rz", "HEAD"], cwd=tmp)
        files = []
        for item in entries.split(b"\0"):
            if not item:
                continue
            meta, raw = item.split(b"\t", 1)
            path = raw.decode("utf8")
            if allowed(channel, path):
                if not meta.startswith(b"100"):
                    raise ValueError("Invalid input type")
                if path.endswith("/digest.md"):
                    # Delivery-only retry checks existence. Never load prior reports into model jobs.
                    (dest / path).parent.mkdir(parents=True, exist_ok=True)
                    (dest / path).touch()
                else:
                    files.append(path)
        if files:
            subprocess.run(["git", "checkout", "HEAD", "--", *files], cwd=tmp, check=True)
        for path in files:
            target = dest / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((Path(tmp) / path).read_bytes())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("channel", choices=("triage", "digest", "vendor"))
    args = parser.parse_args()
    checkout(args.channel, Path("repo-data"), "https://github.com/" + os.environ["GITHUB_REPOSITORY"] + ".git")
