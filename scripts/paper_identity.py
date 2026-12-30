"""Shared identifiers for harvested papers and digest ledger entries."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Optional


def normalize_doi(raw: Optional[str]) -> str:
    doi = (raw or "").strip().lower()
    return re.sub(r"^(?:doi:\s*|https?://(?:dx\.)?doi\.org/)", "", doi).strip()


def numeric_pmid(value: object) -> str:
    text = str(value or "").strip()
    return text if text.isascii() and text.isdigit() and text.strip("0") else ""


def paper_key(doi: Optional[str], title: Optional[str], pmid: object = None) -> str:
    canonical = normalize_doi(doi)
    if canonical:
        return f"doi:{canonical}"
    if numeric_pmid(pmid):
        return f"pmid:{numeric_pmid(pmid)}"
    # Preserve prior ASCII keys but retain non-Latin letters and digits.
    text = unicodedata.normalize("NFC", (title or "").lower())
    norm = "".join(c for c in text if c.isalnum())
    return "title:" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def triage_key(doi: Optional[str], title: Optional[str]) -> str:
    d = (doi or "").strip().lower()
    if d:
        d = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", d)
        return f"doi:{d}"
    t = re.sub(r"[^a-z0-9]+", "", (title or "").lower())
    return f"title:{hashlib.sha256(t.encode('utf-8')).hexdigest()[:16]}"
