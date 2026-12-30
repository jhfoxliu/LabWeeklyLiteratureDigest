#!/usr/bin/env python3
"""
LabWeeklyLiteratureDigest — Deterministic Europe PMC OA Methods Section Extractor (0 LLM Tokens)

Purpose:
  On-demand helper for Searcher or external workers:
  Given a PMCID or Europe PMC fullTextXML URL, extracts the Methods / Experimental Procedures
  plain text and truncates it to a word limit to avoid flooding LLM context with full XML/HTML.

Examples:
  python3 fetch_methods.py --pmcid PMC11223344 --max-words 1200
  python3 fetch_methods.py --url https://www.ebi.ac.uk/europepmc/webservices/rest/PMC11223344/fullTextXML
"""

from __future__ import annotations

import argparse
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from typing import List, Optional, Sequence

WS_RE = re.compile(r"\s+")
METHOD_TITLE_RE = re.compile(
    r"\b(methods?|materials?\s+and\s+methods?|experimental\s+(?:procedures?|section|design)|online\s+methods?)\b",
    re.IGNORECASE,
)


def extract_methods_from_xml(xml_bytes: bytes, max_words: int = 1200) -> str:
    root = ET.fromstring(xml_bytes)
    chunks: List[str] = []

    for sec in root.iter():
        tag = sec.tag.split("}")[-1].lower()
        if tag != "sec":
            continue
        sec_type = (sec.attrib.get("sec-type") or "").lower()
        title_node = None
        for child in sec:
            if child.tag.split("}")[-1].lower() == "title":
                title_node = child
                break
        title_text = "".join(title_node.itertext()).strip() if title_node is not None else ""

        if "method" in sec_type or (title_text and METHOD_TITLE_RE.search(title_text)):
            body_text = WS_RE.sub(" ", "".join(sec.itertext())).strip()
            if body_text and body_text not in chunks:
                chunks.append(body_text)

    if not chunks:
        return ""

    combined = "\n\n".join(chunks)
    words = combined.split()
    if max_words > 0 and len(words) > max_words:
        return " ".join(words[:max_words]) + " ...[truncated]"
    return combined


MAX_XML_BYTES = 16 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_xml(url: str, timeout: int = 25) -> bytes:
    if not re.fullmatch(r"https://www\.ebi\.ac\.uk/europepmc/webservices/rest/(?:PMC|PPR)[0-9]+/fullTextXML", url):
        raise ValueError("Expected a Europe PMC full-text URL")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "LabWeeklyLiteratureDigest-Harvester/1.2 (EuropePMC Methods Extractor)"},
    )
    with urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout) as resp:
        data = resp.read(MAX_XML_BYTES + 1)
        if len(data) > MAX_XML_BYTES:
            raise ValueError("XML response too large")
        return data


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Extract Methods section from Europe PMC OA fullTextXML")
    parser.add_argument("--pmcid", help="PMCID, e.g. PMC11223344")
    parser.add_argument("--url", help="Direct Europe PMC fullTextXML URL")
    parser.add_argument("--max-words", type=int, default=1200, help="Max English words to return (default 1200)")
    parser.add_argument("--timeout", type=int, default=25, help="HTTP timeout seconds (default 25)")
    args = parser.parse_args(argv)

    if not args.pmcid and not args.url:
        parser.error("Provide either --pmcid or --url")

    url = args.url or f"https://www.ebi.ac.uk/europepmc/webservices/rest/{args.pmcid.strip()}/fullTextXML"
    try:
        xml_bytes = fetch_xml(url, timeout=args.timeout)
        text = extract_methods_from_xml(xml_bytes, max_words=args.max_words)
    except Exception as exc:
        print(f"ERROR: failed to fetch/parse {url}: {exc}", file=sys.stderr)
        return 1

    if not text:
        print("NO_METHODS_SECTION_FOUND", file=sys.stderr)
        return 3

    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())