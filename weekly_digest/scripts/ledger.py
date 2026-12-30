"""Reconcile durable paper keys without renaming existing ledger entries."""
from __future__ import annotations

from collections import defaultdict
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from paper_identity import normalize_doi, numeric_pmid, paper_key


def write_json(path, payload, *, sort_keys=False):
    """Replace only a fully written file. The pending queue uses insertion order."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=sort_keys) + "\n"
    temp = NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False)
    try:
        with temp:
            temp.write(buf)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def read_ledger(path):
    if not path or not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or any(not isinstance(r, dict) for r in data.values()):
        raise ValueError(f"{path.name}: expected a mapping of paper keys to records")
    return data


def reconcile_batch(batch, pending, reviewed, quarantined, observations=(), *, force=False):
    """Resolve one-to-one DOI/PMID links and preserve the existing key and FIFO order.

    Observations can include records already filtered by seen_keys. Never enqueue
    observations themselves. Never infer a link from similar titles.
    """
    by_pmid, by_doi = defaultdict(set), defaultdict(set)
    ledgers = (reviewed, quarantined, pending)

    def observe(row):
        doi = normalize_doi(row.get("doi"))
        pmid = numeric_pmid(row.get("pmid"))
        if doi and pmid:
            by_pmid[pmid].add(doi)
            by_doi[doi].add(pmid)

    for ledger in ledgers:
        for row in ledger.values():
            observe(row)
    for row in batch:
        observe(row)
    for row in observations:
        observe(row)

    links = {}
    for pmid, dois in by_pmid.items():
        if len(dois) == 1:
            doi = next(iter(dois))
            if len(by_doi[doi]) == 1:
                links[pmid] = doi
    reverse = {d: p for p, d in links.items()}
    index = defaultdict(set)

    def fill(row):
        doi = normalize_doi(row.get("doi"))
        pmid = numeric_pmid(row.get("pmid"))
        if not doi and pmid in links:
            row["doi"] = links[pmid]
        elif not pmid and doi in reverse:
            row["pmid"] = reverse[doi]
        return paper_key(row.get("doi"), row.get("title"), row.get("pmid"))

    prior_keys = defaultdict(set)
    for ledger in (reviewed, quarantined):
        for key, row in ledger.items():
            identity = fill(row)
            if identity.startswith("title:"):
                identity = key
            if ledger is reviewed:
                prior_keys[identity].add(key)
            if ledger is quarantined or (row.get("reviewed") and not force):
                index[identity].add(key)
    # Retain the earliest queued copy. Never merge merely by display title
    # when the original key predates truncation of the stored title.
    for key, row in list(pending.items()):
        identity = fill(row)
        if identity.startswith("title:"):
            identity = key
        if index.get(identity) and identity.startswith(("pmid:", "doi:")):
            del pending[key]
            continue
        index[identity].add(key)
    for row in batch:
        canonical = fill(row)
        matches = index.get(canonical) or (prior_keys.get(canonical) if force else None)
        if matches:
            row["_paper_key"] = min(matches, key=lambda k: (
                k not in quarantined, not reviewed.get(k, {}).get("reviewed"), k))
    return batch
