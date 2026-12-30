#!/usr/bin/env python3
"""
LabWeeklyLiteratureDigest Vendor Tool Harvester (Tuesday Scheduled Job, 0 LLM Tokens)

Fetches configured vendor enzyme & molecular tool feeds (RSS/Atom, XML sitemaps,
JSON endpoints, or static watchlists), filters to nucleic-acid molecular biology
reagents, deduplicates across feeds by canonical title/URL, and diffs against
the unified persistent registry (`registry/items.json`).

Only brand-new items absent from the registry are written to `vendor_new.jsonl`.
If `new_count == 0`, downstream LLM vendor triage is skipped completely (0 tokens).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from registry_db import RegistryDB, normalize_item_id, utc_now_iso  # noqa: E402
import lab_weekly_literature_digest_security_gates as sg  # noqa: E402

USER_AGENT = "LabWeeklyLiteratureDigest-VendorWatch/1.1"

MOCK_VENDORS = [
    {
        "vendor": "NEB",
        "catalog_id": "M0699",
        "title": "Hi-T7 RNA Polymerase (Thermostable 50C IVT Enzyme)",
        "url": "https://www.neb.com/en-us/products/m0658-hi-t7-rna-polymerase",
        "summary": "Thermostable T7 RNA polymerase active at 50C for reduced dsRNA byproducts during in vitro transcription.",
    },
    {
        "vendor": "IDT",
        "catalog_id": "ALT-R-CAS12A-ULTRA",
        "title": "Alt-R A.s. Cas12a (Cpf1) Ultra V3 Endonuclease",
        "url": "https://www.idtdna.com/pages/products/crispr-genome-editing/alt-r-crispr-cpf1-system",
        "summary": "Engineered Cas12a nuclease recognizing TTTV PAM with staggered 5' overhang cleavage.",
    },
]

# Trailing publisher suffix commonly appended by Google News RSS (e.g. " - Business Wire")
_PUBLISHER_SUFFIX_RE = re.compile(r"\s+[-–—|]\s+[^-–—|]{2,60}$")


def _strip_publisher_suffix(title: str) -> str:
    cleaned = title.strip()
    m = _PUBLISHER_SUFFIX_RE.search(cleaned)
    if m and m.start() >= 20:
        return cleaned[: m.start()].strip()
    return cleaned


def _slugify(text: str, max_len: int = 48) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:max_len] or hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def _canonical_title_key(title: str) -> str:
    """Stable cross-vendor deduplication key ignoring trailing news-publisher suffixes."""
    base = _strip_publisher_suffix(title)
    s = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
    return s[:72]


def _extract_catalog_id(title: str, url: str) -> str:
    # Avoid matching random base64 tokens inside Google News redirect URLs
    sources = (title,) if "news.google.com/" in (url or "").lower() else (url, title)
    for src in sources:
        m = re.search(r"\b([A-Z]{1,3}\d{4}[A-Z]?)\b", src or "", re.I)
        if m:
            return m.group(1).upper()
    return _slugify(_strip_publisher_suffix(title))


def _fetch_text(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _parse_rss_or_atom(xml_text: str, vendor: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    root = ET.fromstring(xml_text)

    # RSS 2.0 <item>
    for el in root.findall(".//item"):
        title = (el.findtext("title") or "").strip()
        link = (el.findtext("link") or "").strip()
        desc = re.sub(r"<[^>]+>", " ", (el.findtext("description") or "")).strip()
        desc = re.sub(r"\s+", " ", desc)[:600]
        if title:
            cat = _extract_catalog_id(title, link)
            items.append(
                {
                    "vendor": vendor,
                    "catalog_id": cat,
                    "title": title,
                    "url": link,
                    "summary": desc,
                }
            )

    # Atom <entry>
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    for el in root.findall(".//atom:entry", ns):
        title = (el.findtext("atom:title", default="", namespaces=ns) or "").strip()
        link_el = el.find("atom:link", ns)
        link = (link_el.attrib.get("href", "") if link_el is not None else "").strip()
        desc = (el.findtext("atom:summary", default="", namespaces=ns) or "").strip()
        desc = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", desc))[:600]
        if title:
            cat = _extract_catalog_id(title, link)
            items.append(
                {
                    "vendor": vendor,
                    "catalog_id": cat,
                    "title": title,
                    "url": link,
                    "summary": desc,
                }
            )
    return items


def _parse_sitemap(xml_text: str, vendor: str, url_pattern: str) -> list[dict[str, Any]]:
    rx = re.compile(url_pattern, re.I) if url_pattern else None
    items: list[dict[str, Any]] = []
    root = ET.fromstring(xml_text)
    for loc in root.iter():
        if loc.tag.endswith("loc") and loc.text:
            u = loc.text.strip()
            if rx and not rx.search(u):
                continue
            slug = u.rstrip("/").split("/")[-1]
            cat = _extract_catalog_id(slug, u)
            title = slug.replace("-", " ").title()
            items.append(
                {
                    "vendor": vendor,
                    "catalog_id": cat,
                    "title": title,
                    "url": u,
                    "summary": "",
                }
            )
    return items


def _passes_filter(item: dict[str, Any], include_kw: list[str], exclude_kw: list[str]) -> bool:
    blob = f"{item.get('title', '')} {item.get('summary', '')} {item.get('url', '')}".lower()
    if any(kw.lower() in blob for kw in exclude_kw):
        return False
    if not include_kw:
        return True
    return any(kw.lower() in blob for kw in include_kw)


def harvest_vendors(
    config_path: Path,
    registry_dir: Path,
    out_all: Path,
    out_new: Path,
    *,
    mock_vendors: bool = False,
    backlog: Path | None = None,
) -> dict[str, Any]:
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    include_kw = cfg.get("filters", {}).get("include_keywords", [])
    exclude_kw = cfg.get("filters", {}).get("exclude_keywords", [])

    raw_items: list[dict[str, Any]] = []
    source_stats: list[dict[str, Any]] = []

    if mock_vendors:
        raw_items.extend(MOCK_VENDORS)
        source_stats.append({"source": "mock_vendors", "fetched": len(MOCK_VENDORS), "status": "ok"})
    else:
        for src in cfg.get("sources", []):
            if not src.get("enabled", True):
                continue
            sid = src.get("id", "unknown")
            vendor = src.get("vendor", "Unknown")
            stype = src.get("type", "rss")
            timeout = int(src.get("timeout_sec", 20))
            try:
                if stype == "static_list":
                    fetched = list(src.get("items", []))
                elif stype == "rss":
                    fetched = _parse_rss_or_atom(_fetch_text(src["url"], timeout=timeout), vendor)
                elif stype == "sitemap_xml":
                    fetched = _parse_sitemap(
                        _fetch_text(src["url"], timeout=timeout),
                        vendor,
                        src.get("url_pattern", ""),
                    )
                elif stype == "json":
                    data = json.loads(_fetch_text(src["url"], timeout=timeout))
                    fetched = data if isinstance(data, list) else data.get("items", [])
                else:
                    raise ValueError(f"Unsupported source type: {stype}")
                for it in fetched:
                    it.setdefault("vendor", vendor)
                    it.setdefault("source_id", sid)
                raw_items.extend(fetched)
                source_stats.append({"source": sid, "fetched": len(fetched), "status": "ok"})
            except (urllib.error.URLError, TimeoutError, ET.ParseError, ValueError, OSError) as exc:
                print(f"[harvest_vendors] Warning: source '{sid}' failed: {exc}", file=sys.stderr)
                source_stats.append({"source": sid, "fetched": 0, "status": f"error: {exc}"})

    # Filter & deduplicate within current harvest (by item_id, canonical title key, and URL)
    dedup: dict[str, dict[str, Any]] = {}
    seen_title_keys: set[str] = set()
    seen_urls: set[str] = set()
    skipped_cross_vendor_dups = 0
    security_dropped = 0
    ingress_filter = sg.IngressSecurityFilter(
        max_chars=4000,
        max_per_domain_per_day=100,
        require_biotech_domain=True,
        enable_dedup=True,
    )

    for it in raw_items:
        if not _passes_filter(it, include_kw, exclude_kw):
            continue
        vendor = it.get("vendor", "Unknown")
        raw_title = (it.get("title") or "").strip()
        raw_summary = (it.get("summary") or "").strip()
        url = (it.get("url") or "").strip()

        # L1 Gate 1-5 deterministic static pre-filter (0 LLM tokens, in-memory)
        combined = f"{raw_title}\n{raw_summary}".strip()
        sec_res = ingress_filter.process(combined, source_url=url)
        if not sec_res.accepted:
            security_dropped += 1
            continue

        title, _ = sg.sanitize_text_gate3(sg.extract_visible_text(raw_title))
        title, _ = sg.strip_llm_control_tokens_gate4(title)
        title = title[:300]
        summary, _ = sg.sanitize_text_gate3(sg.extract_visible_text(raw_summary))
        summary, _ = sg.strip_llm_control_tokens_gate4(summary)
        summary = summary[:2500]

        cat = it.get("catalog_id") or _extract_catalog_id(title, url)
        item_id = normalize_item_id("vendor", cat, vendor=vendor)
        title_key = _canonical_title_key(title)

        if item_id in dedup or (title_key and title_key in seen_title_keys) or (url and url in seen_urls):
            skipped_cross_vendor_dups += 1
            continue

        dedup[item_id] = {
            "item_id": item_id,
            "source_type": "vendor",
            "vendor": vendor,
            "catalog_id": cat,
            "title": title,
            "url": url,
            "summary": summary,
            "harvested_at": utc_now_iso(),
        }
        if title_key:
            seen_title_keys.add(title_key)
        if url:
            seen_urls.add(url)

    db = RegistryDB(registry_dir)
    known = db.load_items()
    known_title_keys = {
        _canonical_title_key(v.get("title", ""))
        for v in known.values()
        if v.get("source_type") == "vendor" and v.get("title")
    }
    known_urls = {
        (v.get("url") or "").strip()
        for v in known.values()
        if v.get("source_type") == "vendor" and v.get("url")
    }

    all_list = [dedup[k] for k in sorted(dedup)]
    new_list: list[dict[str, Any]] = []
    # Keep unreviewed entries even after they disappear from a rolling feed.
    pending = {}
    if backlog and backlog.is_file() and not mock_vendors:
        for line in backlog.read_text("utf-8").splitlines():
            if line.strip():
                item = json.loads(line)
                pending[item["item_id"]] = item
    pending.update((item["item_id"], item) for item in all_list)
    skipped_known = 0
    for it in pending.values():
        tkey = _canonical_title_key(it["title"])
        if it["item_id"] in known or (tkey and tkey in known_title_keys) or (it["url"] and it["url"] in known_urls):
            skipped_known += 1
            continue
        new_list.append(it)

    out_all.parent.mkdir(parents=True, exist_ok=True)
    out_new.parent.mkdir(parents=True, exist_ok=True)
    out_all.write_text(
        ("\n".join(json.dumps(x, ensure_ascii=False) for x in all_list) + "\n") if all_list else "",
        encoding="utf-8",
    )
    out_new.write_text(
        ("\n".join(json.dumps(x, ensure_ascii=False) for x in new_list) + "\n") if new_list else "",
        encoding="utf-8",
    )

    summary = {
        "harvested_at": utc_now_iso(),
        "total_matched": len(all_list),
        "new_count": len(new_list),
        "skipped_known": skipped_known,
        "skipped_cross_vendor_dups": skipped_cross_vendor_dups,
        "security_dropped": security_dropped,
        "sources": source_stats,
    }
    return summary


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="LabWeeklyLiteratureDigest Vendor Tool Harvester (0 LLM Tokens)")
    p.add_argument("--config", default=str(SCRIPT_DIR.parent / "config" / "vendor_watch_config.json"))
    p.add_argument("--registry-dir", default="registry")
    p.add_argument("--out-all", default="candidates/vendor_all.jsonl")
    p.add_argument("--backlog", type=Path)
    p.add_argument("--out-new", default="candidates/vendor_new.jsonl")
    p.add_argument("--mock-vendors", action="store_true", help="Use built-in mock vendor items (no network)")
    args = p.parse_args(argv)

    summary = harvest_vendors(
        Path(args.config),
        Path(args.registry_dir),
        Path(args.out_all),
        Path(args.out_new),
        mock_vendors=args.mock_vendors,
        backlog=args.backlog,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as fh:
            fh.write(f"new_count={summary['new_count']}\n")
            fh.write(f"total_matched={summary['total_matched']}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())