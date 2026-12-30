"""Recover unambiguous identifiers from the data branch. Read-only by default."""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path

from ledger import read_ledger, reconcile_batch, write_json
from paper_identity import normalize_doi, numeric_pmid, paper_key

FILES = ("pending_queue.json", "reviewed_papers.json", "quarantined_papers.json")
MARKER = "identity_upgrade_v13.json"


def upgrade(root: Path, apply=False, once=False):
    if not root.is_dir():
        raise ValueError("Data checkout not found")
    digests = root / "digests"
    marker = digests / MARKER
    if once and marker.is_file():
        return {"already_applied": True}
    if not (root / "candidates").is_dir() and not digests.is_dir():
        raise ValueError("Expected a data checkout containing candidates/ or digests/")
    tables = [read_ledger(digests / f) for f in FILES]
    before = [json.dumps(t) for t in tables]
    archive = root / "candidates"
    paths = sorted(archive.glob("candidates_*.jsonl")) + sorted((archive / "batches").glob("*.jsonl"))
    if (archive / "latest.jsonl").is_file():
        paths.append(archive / "latest.jsonl")
    # Match old title keys only to an exact archived title with no DOI.
    # Never reconstruct a missing identifier from a peer's similar title.
    wanted = {key for table in tables for key in table if key.startswith("title:")}
    titles = defaultdict(set)
    pairs = set()
    invalid = 0
    for path in paths:
        with path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                    if not isinstance(item, dict):
                        raise ValueError
                    doi = normalize_doi(item.get("doi"))
                    pmid = numeric_pmid(item.get("pmid"))
                    title = (item.get("title") or "").strip()
                except (AttributeError, ValueError, TypeError):
                    invalid += 1
                    continue
                if doi and pmid:
                    pairs.add((doi, pmid))
                if title and not doi and pmid:
                    key = paper_key("", title)
                    if key in wanted:
                        titles[(key, title)].add(pmid)
    changed = 0
    ambiguous = 0
    # A damaged archive could hide a conflicting title match.
    if not invalid:
        for table in tables:
            for key, record in table.items():
                matches = titles.get((key, (record.get("title") or "").strip()), set())
                if not record.get("pmid") and not record.get("doi") and matches:
                    if len(matches) == 1:
                        record["pmid"] = next(iter(matches))
                    else:
                        ambiguous += 1
        reconcile_batch([], *tables, observations=(
            {"doi": doi, "pmid": pmid} for doi, pmid in pairs))
    for i, table in enumerate(tables):
        if before[i] != json.dumps(table):
            changed += 1
            if apply:
                write_json(digests / FILES[i], table, sort_keys=i != 0)
    result = {"archives": len(paths), "invalid_rows": invalid, "ambiguous_titles": ambiguous,
              "changed_ledgers": changed, "applied": bool(apply and not invalid)}
    if apply and not invalid:
        write_json(marker, result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    result = upgrade(args.root, args.apply, args.once)
    print(json.dumps(result))
    if result.get("invalid_rows"):
        print("WARNING: Archived JSONL has invalid rows. Historical backfill skipped.")
