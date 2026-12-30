#!/usr/bin/env python3
"""
LabWeeklyLiteratureDigest Track B Unified Persistent Registry Database (Literature + Vendor Tools)

Git-native 3-layer persistence for the `data/harvester` branch:
  1. registry/events.jsonl        - Append-only immutable audit log (source of truth)
  2. registry/items.json          - Deterministically materialized state table (clean Git diffs)
  3. registry/lab_weekly_literature_digest_registry.sqlite - Auto-rebuilt SQLite DB for SQL queries & backend sync
  4. registry/STATUS.md           - Auto-generated human-readable status dashboard

Zero external dependencies (Python 3.10+ standard library only).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0.0"

SOURCE_TYPES = ("literature", "vendor")

INTEGRATION_MODES = (
    "new_plugin",
    "existing_feature_update",
    "kernel_rfc",
    "none",
)

STATUSES = (
    "discovered",
    "not_selected",
    "shortlisted",
    "needs_kernel_rfc",
    "deferred",
    "rejected",
    "approved_for_dev",
    "spec_ready",
    "in_dev",
    "implemented",
    "wont_do",
)

# Allowed transitions from each status (None = initial creation).
ALLOWED_TRANSITIONS: dict[str | None, set[str]] = {
    None: set(STATUSES),
    "discovered": {"not_selected", "shortlisted", "needs_kernel_rfc", "deferred", "rejected", "approved_for_dev", "wont_do"},
    "not_selected": {"discovered", "shortlisted", "deferred", "approved_for_dev", "wont_do"},
    "shortlisted": {"approved_for_dev", "needs_kernel_rfc", "deferred", "rejected", "wont_do", "spec_ready"},
    "needs_kernel_rfc": {"approved_for_dev", "spec_ready", "deferred", "rejected", "wont_do"},
    "deferred": {"discovered", "shortlisted", "approved_for_dev", "needs_kernel_rfc", "rejected", "wont_do"},
    "rejected": {"discovered", "shortlisted", "deferred", "approved_for_dev"},
    "approved_for_dev": {"spec_ready", "in_dev", "implemented", "deferred", "wont_do", "needs_kernel_rfc"},
    "spec_ready": {"in_dev", "implemented", "deferred", "wont_do", "approved_for_dev"},
    "in_dev": {"implemented", "deferred", "wont_do", "spec_ready"},
    "implemented": {"in_dev", "approved_for_dev"},
    "wont_do": {"discovered", "deferred", "approved_for_dev"},
}

DECISION_TO_STATUS = {
    "shortlisted": "shortlisted",
    "deferred": "deferred",
    "rejected": "rejected",
    "needs_kernel_rfc": "needs_kernel_rfc",
    "not_selected": "not_selected",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_item_id(source_type: str, raw_id: str, vendor: str | None = None) -> str:
    raw = raw_id.strip()
    if not raw:
        raise ValueError("item_id cannot be empty")
    if source_type == "literature":
        if raw.lower().startswith(("doi:", "pmid:", "lit:", "arxiv:", "biorxiv:")):
            prefix, rest = raw.split(":", 1)
            return f"{prefix.lower()}:{rest.strip().lower()}"
        if raw.startswith("10."):
            return f"doi:{raw.lower()}"
        return f"lit:{raw.lower()}"
    if source_type == "vendor":
        if raw.lower().startswith("vendor:"):
            return raw.lower()
        brand = (vendor or "unknown").strip().lower().replace(" ", "_")
        slug = raw.lower().replace(" ", "_")
        return f"vendor:{brand}:{slug}"
    raise ValueError(f"Unsupported source_type: {source_type}")


class RegistryDB:
    """Append-only event-sourced registry with materialized JSON, SQLite, and Markdown views."""

    def __init__(self, registry_dir: Path | str):
        self.dir = Path(registry_dir)
        self.events_path = self.dir / "events.jsonl"
        self.items_path = self.dir / "items.json"
        self.sqlite_path = self.dir / "lab_weekly_literature_digest_registry.sqlite"
        self.status_md_path = self.dir / "STATUS.md"

    def ensure_initialized(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        if not self.events_path.exists():
            self.events_path.write_text("", encoding="utf-8")

    def read_events(self) -> list[dict[str, Any]]:
        if not self.events_path.exists():
            return []
        events: list[dict[str, Any]] = []
        for line_no, raw in enumerate(self.events_path.read_text(encoding="utf-8").splitlines(), 1):
            line = raw.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"Corrupt JSON in {self.events_path}:{line_no}: {exc}") from exc
        return events

    def append_event(self, event: dict[str, Any]) -> dict[str, Any]:
        self.ensure_initialized()
        if "timestamp" not in event or not event["timestamp"]:
            event["timestamp"] = utc_now_iso()
        with self.events_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
        return event

    def load_items(self) -> dict[str, dict[str, Any]]:
        if self.items_path.exists():
            data = json.loads(self.items_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "items" in data:
                return data["items"]
        return self._fold_events(self.read_events())

    @staticmethod
    def _fold_events(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        items: dict[str, dict[str, Any]] = {}
        for ev in events:
            item_id = ev["item_id"]
            ts = ev.get("timestamp", "")
            action = ev.get("action", "update")
            rec = items.get(item_id)
            if rec is None:
                rec = {
                    "item_id": item_id,
                    "source_type": ev.get("source_type", "vendor" if item_id.startswith("vendor:") else "literature"),
                    "title": ev.get("title", ""),
                    "status": ev.get("to_status", "discovered"),
                    "integration_mode": ev.get("integration_mode", "none"),
                    "vendor": ev.get("vendor"),
                    "catalog_id": ev.get("catalog_id"),
                    "doi": ev.get("doi"),
                    "url": ev.get("url"),
                    "issue_number": ev.get("issue_number"),
                    "pr_number": ev.get("pr_number"),
                    "target_plugin_id": ev.get("target_plugin_id"),
                    "final_score": ev.get("final_score"),
                    "venue_confidence": ev.get("venue_confidence"),
                    "tags": list(ev.get("tags") or []),
                    "created_at": ts,
                    "updated_at": ts,
                    "last_actor": ev.get("actor", "system"),
                    "last_note": ev.get("note", ""),
                    "event_count": 0,
                }
                items[item_id] = rec
            else:
                if ev.get("to_status"):
                    rec["status"] = ev["to_status"]
                if ev.get("title"):
                    rec["title"] = ev["title"]
                if ev.get("integration_mode"):
                    rec["integration_mode"] = ev["integration_mode"]
                for fld in (
                    "vendor",
                    "catalog_id",
                    "doi",
                    "url",
                    "issue_number",
                    "pr_number",
                    "target_plugin_id",
                    "final_score",
                    "venue_confidence",
                ):
                    if ev.get(fld) is not None:
                        rec[fld] = ev[fld]
                if ev.get("tags"):
                    merged = sorted(set(rec.get("tags") or []).union(ev["tags"]))
                    rec["tags"] = merged
                rec["updated_at"] = ts or rec["updated_at"]
                rec["last_actor"] = ev.get("actor", rec["last_actor"])
                if ev.get("note"):
                    rec["last_note"] = ev["note"]

            rec["event_count"] = rec.get("event_count", 0) + 1
            rec["last_action"] = action
        return dict(sorted(items.items(), key=lambda kv: kv[0]))

    def rebuild(self, write_sqlite: bool = True, write_status_md: bool = True) -> dict[str, dict[str, Any]]:
        self.ensure_initialized()
        events = self.read_events()
        items = self._fold_events(events)

        counts_by_status: dict[str, int] = {}
        counts_by_source: dict[str, int] = {}
        for rec in items.values():
            st = rec["status"]
            src = rec["source_type"]
            counts_by_status[st] = counts_by_status.get(st, 0) + 1
            counts_by_source[src] = counts_by_source.get(src, 0) + 1

        payload = {
            "schema_version": SCHEMA_VERSION,
            "generated_at": utc_now_iso(),
            "total_items": len(items),
            "total_events": len(events),
            "counts_by_source": dict(sorted(counts_by_source.items())),
            "counts_by_status": dict(sorted(counts_by_status.items())),
            "items": items,
        }
        self.items_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        if write_sqlite:
            self._rebuild_sqlite(items, events)
        if write_status_md:
            self._write_status_md(items, counts_by_source, counts_by_status)
        return items

    def _rebuild_sqlite(self, items: dict[str, dict[str, Any]], events: list[dict[str, Any]]) -> None:
        tmp_path = self.dir / ".lab_weekly_literature_digest_registry.sqlite.tmp"
        if tmp_path.exists():
            tmp_path.unlink()
        conn = sqlite3.connect(tmp_path)
        try:
            cur = conn.cursor()
            cur.executescript(
                """
                CREATE TABLE items (
                    item_id TEXT PRIMARY KEY,
                    source_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL,
                    integration_mode TEXT,
                    vendor TEXT,
                    catalog_id TEXT,
                    doi TEXT,
                    url TEXT,
                    issue_number INTEGER,
                    pr_number INTEGER,
                    target_plugin_id TEXT,
                    final_score INTEGER,
                    venue_confidence INTEGER,
                    tags_json TEXT,
                    created_at TEXT,
                    updated_at TEXT,
                    last_actor TEXT,
                    last_note TEXT,
                    event_count INTEGER
                );
                CREATE INDEX idx_items_source_status ON items(source_type, status);
                CREATE INDEX idx_items_issue ON items(issue_number);
                CREATE INDEX idx_items_vendor ON items(vendor);

                CREATE TABLE events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    from_status TEXT,
                    to_status TEXT,
                    actor TEXT,
                    ref_url TEXT,
                    note TEXT,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX idx_events_item ON events(item_id);
                CREATE INDEX idx_events_ts ON events(timestamp);
                """
            )
            cur.executemany(
                """
                INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                [
                    (
                        r["item_id"],
                        r["source_type"],
                        r.get("title", ""),
                        r["status"],
                        r.get("integration_mode"),
                        r.get("vendor"),
                        r.get("catalog_id"),
                        r.get("doi"),
                        r.get("url"),
                        r.get("issue_number"),
                        r.get("pr_number"),
                        r.get("target_plugin_id"),
                        r.get("final_score"),
                        r.get("venue_confidence"),
                        json.dumps(r.get("tags") or [], ensure_ascii=False),
                        r.get("created_at"),
                        r.get("updated_at"),
                        r.get("last_actor"),
                        r.get("last_note"),
                        r.get("event_count", 0),
                    )
                    for r in items.values()
                ],
            )
            cur.executemany(
                """
                INSERT INTO events (timestamp, item_id, action, from_status, to_status, actor, ref_url, note, payload_json)
                VALUES (?,?,?,?,?,?,?,?,?)
                """,
                [
                    (
                        ev.get("timestamp", ""),
                        ev["item_id"],
                        ev.get("action", "update"),
                        ev.get("from_status"),
                        ev.get("to_status"),
                        ev.get("actor"),
                        ev.get("ref_url"),
                        ev.get("note"),
                        json.dumps(ev, ensure_ascii=False, sort_keys=True),
                    )
                    for ev in events
                ],
            )
            conn.commit()
        finally:
            conn.close()
        tmp_path.replace(self.sqlite_path)

    def _write_status_md(
        self,
        items: dict[str, dict[str, Any]],
        counts_by_source: dict[str, int],
        counts_by_status: dict[str, int],
    ) -> None:
        sections = [
            ("Approved / Spec / In Development", ("approved_for_dev", "spec_ready", "in_dev")),
            ("Shortlisted & Needs Kernel RFC (Awaiting Decision)", ("shortlisted", "needs_kernel_rfc")),
            ("Deferred / Watchlist", ("deferred",)),
            ("Implemented", ("implemented",)),
            ("Discovered (Untriaged)", ("discovered",)),
        ]
        lines = [
            "# LabWeeklyLiteratureDigest Track B Registry Status",
            "",
            f"- **Updated**: `{utc_now_iso()}`",
            f"- **Total Tracked Items**: `{len(items)}` (literature: `{counts_by_source.get('literature', 0)}`, vendor: `{counts_by_source.get('vendor', 0)}`)",
            "- **By Status**: "
            + ", ".join(f"`{k}`: {v}" for k, v in sorted(counts_by_status.items())),
            "",
        ]
        for heading, st_tuple in sections:
            matched = [r for r in items.values() if r["status"] in st_tuple]
            matched.sort(key=lambda r: (r.get("updated_at") or "", r["item_id"]), reverse=True)
            lines.append(f"## {heading} ({len(matched)})")
            if not matched:
                lines.append("_None._")
                lines.append("")
                continue
            lines.append("| Item ID | Source | Status | Mode | Issue | Title | Updated |")
            lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
            for r in matched:
                title = (r.get("title") or "").replace("|", "\\|").strip()
                if len(title) > 72:
                    title = title[:69] + "..."
                issue = f"#{r['issue_number']}" if r.get("issue_number") else "-"
                mode = r.get("integration_mode") or "-"
                upd = (r.get("updated_at") or "")[:10]
                lines.append(
                    f"| `{r['item_id']}` | {r['source_type']} | `{r['status']}` | `{mode}` | {issue} | {title} | {upd} |"
                )
            lines.append("")

        self.status_md_path.write_text("\n".join(lines), encoding="utf-8")

    # ---- High-level mutations ----

    def register_item(
        self,
        *,
        source_type: str,
        raw_id: str,
        title: str,
        status: str = "discovered",
        actor: str = "harvester",
        vendor: str | None = None,
        catalog_id: str | None = None,
        doi: str | None = None,
        url: str | None = None,
        integration_mode: str = "none",
        note: str = "",
        tags: list[str] | None = None,
        skip_if_exists: bool = True,
    ) -> tuple[str, bool]:
        """Register an item. Returns (normalized_item_id, created_bool)."""
        if source_type not in SOURCE_TYPES:
            raise ValueError(f"Invalid source_type: {source_type}")
        if status not in STATUSES:
            raise ValueError(f"Invalid status: {status}")
        item_id = normalize_item_id(source_type, raw_id, vendor=vendor)
        items = self.load_items()
        if item_id in items and skip_if_exists:
            return item_id, False

        ev: dict[str, Any] = {
            "item_id": item_id,
            "source_type": source_type,
            "action": "discover" if item_id not in items else "upsert",
            "from_status": items[item_id]["status"] if item_id in items else None,
            "to_status": status,
            "title": title.strip(),
            "integration_mode": integration_mode,
            "vendor": vendor,
            "catalog_id": catalog_id,
            "doi": doi,
            "url": url,
            "actor": actor,
            "note": note,
            "tags": tags or [],
        }
        self.append_event(ev)
        return item_id, True

    def transition(
        self,
        *,
        item_id: str,
        to_status: str,
        actor: str,
        note: str = "",
        action: str = "transition",
        ref_url: str | None = None,
        issue_number: int | None = None,
        pr_number: int | None = None,
        integration_mode: str | None = None,
        target_plugin_id: str | None = None,
        final_score: int | None = None,
        venue_confidence: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        if to_status not in STATUSES:
            raise ValueError(f"Invalid target status: {to_status}. Allowed: {STATUSES}")
        if integration_mode is not None and integration_mode not in INTEGRATION_MODES:
            raise ValueError(f"Invalid integration_mode: {integration_mode}")

        items = self.load_items()
        if item_id not in items:
            raise KeyError(f"Item not found in registry: {item_id}")
        cur_status = items[item_id]["status"]
        if not force and cur_status != to_status:
            allowed = ALLOWED_TRANSITIONS.get(cur_status, set())
            if to_status not in allowed:
                raise ValueError(
                    f"Disallowed transition for {item_id}: {cur_status} -> {to_status} "
                    f"(allowed: {sorted(allowed)}). Use --force to override."
                )

        ev: dict[str, Any] = {
            "item_id": item_id,
            "source_type": items[item_id]["source_type"],
            "action": action,
            "from_status": cur_status,
            "to_status": to_status,
            "actor": actor,
            "note": note,
        }
        if ref_url:
            ev["ref_url"] = ref_url
        if issue_number is not None:
            ev["issue_number"] = issue_number
        if pr_number is not None:
            ev["pr_number"] = pr_number
        if integration_mode is not None:
            ev["integration_mode"] = integration_mode
        if target_plugin_id is not None:
            ev["target_plugin_id"] = target_plugin_id
        if final_score is not None:
            ev["final_score"] = final_score
        if venue_confidence is not None:
            ev["venue_confidence"] = venue_confidence

        self.append_event(ev)
        updated = self.rebuild()
        return updated[item_id]

    def migrate_reviewed_papers(self, reviewed_json_path: Path) -> tuple[int, int]:
        """Idempotently migrate legacy triage/reviewed_papers.json into the unified registry."""
        raw = json.loads(reviewed_json_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("reviewed_papers.json must be a JSON object keyed by paper ID")

        existing = self.load_items()
        imported = 0
        skipped = 0
        for key, entry in sorted(raw.items()):
            item_id = normalize_item_id("literature", key)
            if item_id in existing:
                skipped += 1
                continue
            decision = str(entry.get("stage2a_decision", "not_selected"))
            status = DECISION_TO_STATUS.get(decision, "not_selected")
            ev = {
                "timestamp": (entry.get("stage2a_date") or utc_now_iso()[:10]) + "T00:00:00Z",
                "item_id": item_id,
                "source_type": "literature",
                "action": "migrate_reviewed_papers",
                "from_status": None,
                "to_status": status,
                "title": entry.get("title", ""),
                "doi": entry.get("doi"),
                "url": f"https://doi.org/{entry['doi']}" if entry.get("doi") else None,
                "integration_mode": "none",
                "actor": "migration:reviewed_papers",
                "note": f"Migrated from reviewed_papers.json (stage2a_decision={decision})",
            }
            self.append_event(ev)
            imported += 1

        self.rebuild()
        return imported, skipped

    @staticmethod
    def _as_record_list(doc: Any, key: str) -> list[dict[str, Any]]:
        if isinstance(doc, list):
            return [x for x in doc if isinstance(x, dict)]
        if isinstance(doc, dict):
            val = doc.get(key, [])
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
        return []

    @staticmethod
    def resolve_triage_ref(
        v: dict[str, Any],
        pitch: dict[str, Any],
        source_type: str = "literature",
    ) -> tuple[str, str | None, str | None]:
        """Resolve (normalized_item_id, doi, url) from verdict + pitch entries (handles dict/str sourceApiRef)."""
        pid = str(v.get("pitchId") or pitch.get("pitchId") or "")
        src_ref = pitch.get("sourceApiRef")
        ref_doi: str | None = None
        ref_url: str | None = None
        ref_id: str | None = None
        if isinstance(src_ref, dict):
            ref_doi = src_ref.get("doi") or None
            ref_url = src_ref.get("url") or None
            ref_id = ref_doi or src_ref.get("pmid") or src_ref.get("id") or ref_url
        elif isinstance(src_ref, str) and src_ref.strip():
            ref_id = src_ref.strip()

        doi = pitch.get("doi") or ref_doi
        url = pitch.get("url") or ref_url
        raw_ref = v.get("itemId") or pitch.get("itemId") or doi or ref_id or pid
        vendor = pitch.get("vendor")
        item_id = normalize_item_id(source_type, str(raw_ref), vendor=vendor)
        return item_id, doi, url

    def ingest_triage_verdict(
        self,
        verdict_path: Path,
        pitches_path: Path | None = None,
        source_type: str = "literature",
        actor: str = "auditor:triage",
    ) -> int:
        """Ingest 04_verdict.json (and optional 01_pitches.json) into the unified registry."""
        verdict_doc = json.loads(verdict_path.read_text(encoding="utf-8"))
        pitches_by_id: dict[str, dict[str, Any]] = {}
        if pitches_path and pitches_path.exists():
            p_doc = json.loads(pitches_path.read_text(encoding="utf-8"))
            for p in self._as_record_list(p_doc, "pitches"):
                if p.get("pitchId"):
                    pitches_by_id[p["pitchId"]] = p

        items = self.load_items()
        count = 0
        for v in self._as_record_list(verdict_doc, "verdicts"):
            pid = v.get("pitchId", "")
            pitch = pitches_by_id.get(pid, {})
            vendor = pitch.get("vendor")
            item_id, doi, url = self.resolve_triage_ref(v, pitch, source_type=source_type)
            decision = str(v.get("decision", "deferred"))
            to_status = DECISION_TO_STATUS.get(decision, "deferred")
            mode = v.get("recommendedIntegration") or pitch.get("integrationMode") or "none"
            if mode not in INTEGRATION_MODES:
                mode = "none"

            prev_status = items[item_id]["status"] if item_id in items else "discovered"
            prev_title = items[item_id].get("title", "") if item_id in items else ""
            if item_id not in items:
                self.register_item(
                    source_type=source_type,
                    raw_id=item_id,
                    title=pitch.get("title") or v.get("title") or pid,
                    status="discovered",
                    actor="triage_ingest",
                    vendor=vendor,
                    doi=doi,
                    url=url,
                    skip_if_exists=True,
                )
                items[item_id] = {"status": "discovered", "title": pitch.get("title") or v.get("title") or pid}

            self.append_event(
                {
                    "item_id": item_id,
                    "source_type": source_type,
                    "action": "triage_verdict",
                    "from_status": prev_status,
                    "to_status": to_status,
                    "title": pitch.get("title") or v.get("title") or prev_title,
                    "integration_mode": mode,
                    "final_score": v.get("finalScore"),
                    "venue_confidence": v.get("venueConfidence"),
                    "actor": actor,
                    "note": (v.get("rationale") or "")[:300],
                }
            )
            count += 1

        self.rebuild()
        return count


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="LabWeeklyLiteratureDigest Track B Unified Registry Database CLI")
    p.add_argument("--registry-dir", default="registry", help="Path to registry directory (default: registry)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="Initialize an empty registry directory")
    sub.add_parser("rebuild", help="Rebuild items.json, lab_weekly_literature_digest_registry.sqlite, and STATUS.md from events.jsonl")

    m = sub.add_parser("migrate-reviewed", help="Migrate legacy triage/reviewed_papers.json into registry")
    m.add_argument("--reviewed-json", required=True, help="Path to reviewed_papers.json")

    u = sub.add_parser("upsert", help="Register a new literature or vendor item")
    u.add_argument("--source-type", choices=SOURCE_TYPES, required=True)
    u.add_argument("--id", required=True, help="DOI, catalog ID, or normalized item_id")
    u.add_argument("--title", required=True)
    u.add_argument("--vendor", default=None)
    u.add_argument("--catalog-id", default=None)
    u.add_argument("--doi", default=None)
    u.add_argument("--url", default=None)
    u.add_argument("--status", choices=STATUSES, default="discovered")
    u.add_argument("--mode", choices=INTEGRATION_MODES, default="none")
    u.add_argument("--actor", default="harvester")
    u.add_argument("--note", default="")
    u.add_argument("--update-existing", action="store_true", help="Append event even if item already exists")

    t = sub.add_parser("transition", help="Transition an existing item to a new lifecycle status")
    t.add_argument("--item-id", required=True)
    t.add_argument("--to", choices=STATUSES, required=True)
    t.add_argument("--actor", required=True)
    t.add_argument("--note", default="")
    t.add_argument("--action", default="transition")
    t.add_argument("--ref-url", default=None)
    t.add_argument("--issue", type=int, default=None)
    t.add_argument("--pr", type=int, default=None)
    t.add_argument("--mode", choices=INTEGRATION_MODES, default=None)
    t.add_argument("--target-plugin", default=None)
    t.add_argument("--force", action="store_true")

    ing = sub.add_parser("ingest-triage", help="Ingest 04_verdict.json into registry")
    ing.add_argument("--verdict", required=True)
    ing.add_argument("--pitches", default=None)
    ing.add_argument("--source-type", choices=SOURCE_TYPES, default="literature")
    ing.add_argument("--actor", default="auditor:triage")

    q = sub.add_parser("query", help="Query items from the registry")
    q.add_argument("--source-type", choices=SOURCE_TYPES, default=None)
    q.add_argument("--status", choices=STATUSES, default=None)
    q.add_argument("--vendor", default=None)
    q.add_argument("--issue", type=int, default=None)
    q.add_argument("--json", action="store_true", dest="as_json")

    d = sub.add_parser("diff-known", help="Filter JSONL candidates to only items not yet in registry")
    d.add_argument("--input", required=True, help="Input candidates JSONL")
    d.add_argument("--output", required=True, help="Output JSONL containing only unknown/new items")
    d.add_argument("--source-type", choices=SOURCE_TYPES, required=True)
    d.add_argument("--id-field", default="item_id", help="Field name holding raw ID (default: item_id)")
    d.add_argument("--vendor-field", default="vendor", help="Optional vendor field name")

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    db = RegistryDB(args.registry_dir)

    if args.cmd == "init":
        db.rebuild()
        print(f"Initialized registry at {db.dir}")
        return 0

    if args.cmd == "rebuild":
        items = db.rebuild()
        print(f"Rebuilt registry: {len(items)} items")
        return 0

    if args.cmd == "migrate-reviewed":
        imported, skipped = db.migrate_reviewed_papers(Path(args.reviewed_json))
        print(f"Migrated reviewed_papers.json: imported={imported}, skipped={skipped}")
        return 0

    if args.cmd == "upsert":
        item_id, created = db.register_item(
            source_type=args.source_type,
            raw_id=args.id,
            title=args.title,
            status=args.status,
            actor=args.actor,
            vendor=args.vendor,
            catalog_id=args.catalog_id,
            doi=args.doi,
            url=args.url,
            integration_mode=args.mode,
            note=args.note,
            skip_if_exists=not args.update_existing,
        )
        if created:
            db.rebuild()
        print(json.dumps({"item_id": item_id, "created": created}, ensure_ascii=False))
        return 0

    if args.cmd == "transition":
        rec = db.transition(
            item_id=args.item_id,
            to_status=args.to,
            actor=args.actor,
            note=args.note,
            action=args.action,
            ref_url=args.ref_url,
            issue_number=args.issue,
            pr_number=args.pr,
            integration_mode=args.mode,
            target_plugin_id=args.target_plugin,
            force=args.force,
        )
        print(json.dumps(rec, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "ingest-triage":
        n = db.ingest_triage_verdict(
            Path(args.verdict),
            Path(args.pitches) if args.pitches else None,
            source_type=args.source_type,
            actor=args.actor,
        )
        print(f"Ingested {n} verdict(s) into {db.dir}")
        return 0

    if args.cmd == "query":
        items = list(db.load_items().values())
        if args.source_type:
            items = [r for r in items if r["source_type"] == args.source_type]
        if args.status:
            items = [r for r in items if r["status"] == args.status]
        if args.vendor:
            items = [r for r in items if (r.get("vendor") or "").lower() == args.vendor.lower()]
        if args.issue is not None:
            items = [r for r in items if r.get("issue_number") == args.issue]
        if args.as_json:
            print(json.dumps(items, ensure_ascii=False, indent=2))
        else:
            for r in items:
                print(f"{r['item_id']}\t{r['source_type']}\t{r['status']}\t{r.get('issue_number') or '-'}\t{r.get('title','')[:70]}")
        return 0

    if args.cmd == "diff-known":
        known = db.load_items()
        kept: list[str] = []
        total_in = 0
        for raw in Path(args.input).read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line:
                continue
            total_in += 1
            obj = json.loads(line)
            raw_id = obj.get(args.id_field) or obj.get("doi") or obj.get("id")
            if not raw_id:
                continue
            nid = normalize_item_id(args.source_type, str(raw_id), vendor=obj.get(args.vendor_field))
            if nid not in known:
                obj["item_id"] = nid
                kept.append(json.dumps(obj, ensure_ascii=False))
        Path(args.output).write_text(("\n".join(kept) + "\n") if kept else "", encoding="utf-8")
        print(json.dumps({"total_in": total_in, "new_count": len(kept), "skipped_known": total_in - len(kept)}))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())