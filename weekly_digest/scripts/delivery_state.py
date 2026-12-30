#!/usr/bin/env python3
"""
delivery_state.py — Schema-v2 Delivery State Manager (Zero-Dependency)

Centralizes delivery_status.json lifecycle for literature_digest.yml:
  1. Legacy v5 -> v2 migration: converts plaintext email fields into opaque
     SHA-256 recipient IDs (rcpt_<12hex>) and strips all non-allowlisted keys
     so zero plaintext email addresses or raw SMTP error strings remain on disk.
  2. Scope preservation: never expands an existing report's recipient scope to
     newly added EMAIL_TO addresses; pauses safely if legacy scope is unknown.
  3. Unresolved recipient accounting: tracks target IDs removed from current
     EMAIL_TO secrets in `email_unresolved_ids` and only marks `email_status="sent"`
     when EVERY original target recipient is confirmed accepted.
  4. Revision freeze: freezes an archived report_id once ANY external delivery
     (Issue or Email, full, partial, failed, or uncertain) has occurred, forcing
     `--force` re-evaluations to allocate `_rev2`, `_rev3`, ...
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


SCHEMA_VERSION = 2

ALLOWED_STATUS_KEYS = frozenset({
    "schema_version",
    "report_id",
    "issue_status",
    "issue_number",
    "issue_url",
    "email_status",
    "email_sent",
    "email_recipient_ids",
    "email_accepted_ids",
    "email_refused_retryable_ids",
    "email_refused_permanent_ids",
    "email_uncertain_ids",
    "email_unresolved_ids",
    "email_error_type",
    "email_attempt_started_at",
    "legacy_migrated",
})

FROZEN_EMAIL_STATUSES = frozenset({
    "sent",
    "uncertain",
    "failed",
    "permanent_failure",
    "unresolved_recipients",
})

FROZEN_ISSUE_STATUSES = frozenset({
    "sent",
    "uncertain",
})


def recipient_id(email: str) -> str:
    """Deterministic opaque recipient identifier (no plaintext email in state/logs)."""
    norm = (email or "").strip().lower()
    if norm.startswith("rcpt_") and len(norm) == 17 and all(c in "0123456789abcdef" for c in norm[5:]):
        return norm
    return "rcpt_" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]


def parse_email_csv(raw: str) -> List[str]:
    out: List[str] = []
    seen = set()
    for part in (raw or "").split(","):
        addr = part.strip()
        if addr and addr.lower() not in seen:
            seen.add(addr.lower())
            out.append(addr)
    return out


def current_secret_emails_from_env() -> List[str]:
    smtp_ready = bool(
        os.environ.get("SMTP_HOST", "").strip()
        and os.environ.get("SMTP_USER", "").strip()
        and os.environ.get("SMTP_PASS", "").strip()
    )
    raw_to = os.environ.get("EMAIL_TO", "").strip() or (
        os.environ.get("SMTP_USER", "").strip() if smtp_ready else ""
    )
    return parse_email_csv(raw_to)


def _dedup_ordered(items: Iterable[str]) -> List[str]:
    out: List[str] = []
    seen = set()
    for item in items:
        s = str(item or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _extract_code(info: Any, default_code: int = 0) -> int:
    if isinstance(info, dict):
        try:
            return int(info.get("code", default_code) or default_code)
        except (TypeError, ValueError):
            return default_code
    if isinstance(info, int):
        return info
    if isinstance(info, (list, tuple)) and info:
        try:
            return int(info[0])
        except (TypeError, ValueError):
            return default_code
    return default_code


def _convert_refused_map(raw_map: Any, default_code: int) -> Dict[str, Dict[str, int]]:
    out: Dict[str, Dict[str, int]] = {}
    if isinstance(raw_map, dict):
        for k, v in raw_map.items():
            if not str(k or "").strip():
                continue
            rid = recipient_id(str(k))
            out[rid] = {"code": _extract_code(v, default_code)}
    elif isinstance(raw_map, list):
        for k in raw_map:
            if not str(k or "").strip():
                continue
            rid = recipient_id(str(k))
            out[rid] = {"code": default_code}
    return out


def migrate_and_sanitize_status(
    raw_st: Optional[Dict[str, Any]],
    report_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Migrate any legacy v5 plaintext fields into schema-v2 opaque recipient IDs
    and return a freshly constructed dict containing ONLY allowlisted keys.
    """
    if raw_st is not None and not isinstance(raw_st, dict):
        raise ValueError("Expected a delivery status object")
    src = dict(raw_st or {})
    for field in (
        "email_recipients", "email_recipient_ids",
        "email_accepted", "email_accepted_ids",
        "email_uncertain", "email_uncertain_ids", "email_unresolved_ids",
    ):
        if field in src and (not isinstance(src[field], list) or
                             any(not isinstance(x, str) or not x.strip() for x in src[field])):
            raise ValueError(f"Invalid recipient list: {field}")
    for field in (
        "email_refused_retryable", "email_refused_retryable_ids",
        "email_refused_permanent", "email_refused_permanent_ids",
    ):
        if field not in src:
            continue
        entries = src[field]
        if not isinstance(entries, (dict, list)) or any(
            not isinstance(addr, str) or not addr.strip() for addr in entries
        ):
            raise ValueError(f"Invalid refusal records: {field}")
    legacy_keys_present = any(
        k in src
        for k in (
            "email_recipients",
            "email_accepted",
            "email_refused_retryable",
            "email_refused_permanent",
            "email_uncertain",
            "email_error",
            "last_error",
        )
    )

    # 1. Reconcile v2 opaque IDs with migrated v5 plaintext fields; detect mixed-version scope conflicts
    v2_target_ids = _dedup_ordered(
        [recipient_id(x) for x in (src.get("email_recipient_ids") or []) if str(x or "").strip()]
    )
    legacy_key_present = "email_recipients" in src and src.get("email_recipients") is not None
    legacy_target_ids = _dedup_ordered(
        [recipient_id(x) for x in (src.get("email_recipients") or []) if str(x or "").strip()]
    )
    mixed_scope_conflict = bool(
        v2_target_ids and legacy_key_present and set(v2_target_ids) != set(legacy_target_ids)
    )
    if mixed_scope_conflict:
        # Preserve the original legacy authorized scope (even if explicitly empty) and pause for manual review
        target_ids = legacy_target_ids
    elif legacy_key_present and not v2_target_ids:
        target_ids = legacy_target_ids
    else:
        target_ids = v2_target_ids or legacy_target_ids
    accepted_ids = sorted(
        set(recipient_id(x) for x in (src.get("email_accepted_ids") or []) if str(x or "").strip())
        | set(recipient_id(x) for x in (src.get("email_accepted") or []) if str(x or "").strip())
    )

    ref_retry: Dict[str, Dict[str, int]] = {}
    ref_retry.update(_convert_refused_map(src.get("email_refused_retryable"), default_code=450))
    ref_retry.update(_convert_refused_map(src.get("email_refused_retryable_ids"), default_code=450))

    ref_perm: Dict[str, Dict[str, int]] = {}
    ref_perm.update(_convert_refused_map(src.get("email_refused_permanent"), default_code=550))
    ref_perm.update(_convert_refused_map(src.get("email_refused_permanent_ids"), default_code=550))

    uncertain_ids = sorted(
        set(recipient_id(x) for x in (src.get("email_uncertain_ids") or []) if str(x or "").strip())
        | set(recipient_id(x) for x in (src.get("email_uncertain") or []) if str(x or "").strip())
    )
    unresolved_ids = sorted(
        set(recipient_id(x) for x in (src.get("email_unresolved_ids") or []) if str(x or "").strip())
    )

    # If target_ids was missing on a legacy record that recorded per-recipient outcomes,
    # reconstruct the exact original scope from those recorded recipients.
    # A present but empty list is authoritative, including after migration.
    if "email_recipients" not in src and "email_recipient_ids" not in src:
        reconstructed = _dedup_ordered(
            accepted_ids + sorted(ref_retry.keys()) + sorted(ref_perm.keys()) + uncertain_ids + unresolved_ids
        )
        if reconstructed:
            target_ids = reconstructed

    email_status = str(src.get("email_status") or "").strip()
    if not email_status:
        email_status = "sent" if src.get("email_sent") else "skipped"

    error_type = str(src.get("email_error_type") or "").strip()

    # Safety guard 1: if a mixed-version record has conflicting legacy vs v2 recipient lists,
    # pause it as 'uncertain' instead of merging/expanding scope.
    if mixed_scope_conflict and email_status != "sent":
        email_status = "uncertain"
        error_type = "mixed_version_recipient_conflict"

    # Safety guard 2: if a non-skipped, non-sent record has NO determinable recipient scope,
    # pause it as 'uncertain' instead of falling back to current EMAIL_TO.
    if email_status in ("pending", "failed", "uncertain", "permanent_failure", "unresolved_recipients") and not target_ids:
        email_status = "uncertain"
        if not error_type:
            error_type = "legacy_recipient_scope_unknown"

    # Build clean allowlisted dict from scratch (drops all legacy plaintext keys)
    clean: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "report_id": str(src.get("report_id") or report_id or "").strip(),
        "issue_status": str(src.get("issue_status") or ("sent" if src.get("issue_number") else "skipped")).strip(),
    }
    if src.get("issue_number") is not None:
        clean["issue_number"] = src["issue_number"]
    if src.get("issue_url"):
        clean["issue_url"] = str(src["issue_url"]).strip()

    clean["email_status"] = email_status
    if "email_sent" in src:
        clean["email_sent"] = bool(src["email_sent"])
    clean["email_recipient_ids"] = target_ids
    clean["email_accepted_ids"] = accepted_ids
    clean["email_refused_retryable_ids"] = ref_retry
    clean["email_refused_permanent_ids"] = ref_perm
    clean["email_uncertain_ids"] = uncertain_ids
    clean["email_unresolved_ids"] = unresolved_ids

    if error_type:
        clean["email_error_type"] = error_type
    if src.get("email_attempt_started_at"):
        clean["email_attempt_started_at"] = str(src["email_attempt_started_at"]).strip()
    if legacy_keys_present or src.get("legacy_migrated"):
        clean["legacy_migrated"] = True

    # Final assertion: only allowlisted keys ever leave this function
    return {k: v for k, v in clean.items() if k in ALLOWED_STATUS_KEYS}


def is_report_frozen(raw_st: Optional[Dict[str, Any]]) -> bool:
    """
    Return True if ANY external delivery (Issue or Email — full, partial,
    failed, or uncertain) has been attempted or completed for this report.
    """
    if not isinstance(raw_st, dict) or not raw_st:
        return False
    st = migrate_and_sanitize_status(raw_st)
    if st.get("issue_status") in FROZEN_ISSUE_STATUSES:
        return True
    if st.get("issue_number") or st.get("issue_url"):
        return True
    if st.get("email_sent"):
        return True
    if st.get("email_status") in FROZEN_EMAIL_STATUSES:
        return True
    if (
        st.get("email_accepted_ids")
        or st.get("email_uncertain_ids")
        or st.get("email_refused_retryable_ids")
        or st.get("email_refused_permanent_ids")
        or st.get("email_attempt_started_at")
    ):
        return True
    return False


def resolve_revision(digests_root: Path, base_id: str, is_force: bool) -> str:
    """
    On --force re-evaluation, if `base_id` already exists and has any external
    delivery activity (or unreadable status), preserve it untouched and allocate
    `${base_id}_rev2`, `${base_id}_rev3`, ...
    """
    orig_dir = digests_root / base_id
    if is_force and orig_dir.exists():
        st_file = orig_dir / "delivery_status.json"
        frozen = False
        if st_file.exists():
            try:
                st = json.loads(st_file.read_text(encoding="utf-8"))
                frozen = is_report_frozen(st)
            except Exception:
                frozen = True
        if frozen:
            rev = 2
            while (digests_root / f"{base_id}_rev{rev}").exists():
                rev += 1
            return f"{base_id}_rev{rev}"
    return base_id


def init_status(
    status_path: Path,
    report_id: str,
    open_issue: bool,
    current_secret_emails: List[str],
    smtp_ready: bool,
) -> Dict[str, Any]:
    """
    Initialize or sanitize delivery_status.json for a newly produced report.
    Never retains legacy plaintext fields.
    """
    rcpt_ids = [recipient_id(r) for r in current_secret_emails] if smtp_ready else []
    if status_path.exists():
        raw = json.loads(status_path.read_text(encoding="utf-8"))
        st = migrate_and_sanitize_status(raw, report_id=report_id)
        if not st.get("report_id"):
            st["report_id"] = report_id
    else:
        st = migrate_and_sanitize_status(
            {
                "report_id": report_id,
                "issue_status": "pending" if open_issue else "skipped",
                "email_status": "pending" if rcpt_ids else "skipped",
                "email_recipient_ids": rcpt_ids,
                "email_accepted_ids": [],
                "email_refused_retryable_ids": {},
                "email_refused_permanent_ids": {},
                "email_uncertain_ids": [],
                "email_unresolved_ids": [],
            },
            report_id=report_id,
        )

    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.write_text(json.dumps(st, indent=2) + "\n", encoding="utf-8")
    return st


def select_attempts(
    status_path: Path,
    current_secret_emails: List[str],
    allow_uncertain: bool = False,
    allow_unresolved: bool = False,
) -> Tuple[List[str], Dict[str, Any]]:
    """
    Migrate & sanitize status_path, then determine which opaque recipient IDs
    should be attempted right now without ever expanding original scope.
    """
    raw = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}
    st = migrate_and_sanitize_status(raw)

    id_map = {recipient_id(r): r for r in current_secret_emails}
    target_ids = list(st.get("email_recipient_ids") or [])
    accepted = set(st.get("email_accepted_ids") or [])
    perm = set((st.get("email_refused_permanent_ids") or {}).keys())
    uncertain = set(st.get("email_uncertain_ids") or [])
    retryable = set((st.get("email_refused_retryable_ids") or {}).keys())
    email_status = st.get("email_status", "skipped")

    # Never fall back to current EMAIL_TO when target_ids is empty
    if not target_ids:
        status_path.write_text(json.dumps(st, indent=2) + "\n", encoding="utf-8")
        return [], st

    unresolved = sorted(
        rid for rid in target_ids if rid not in id_map and rid not in accepted and rid not in perm
    )
    st["email_unresolved_ids"] = unresolved

    if email_status == "pending":
        to_try = [rid for rid in target_ids if rid in id_map and rid not in accepted and rid not in perm]
    elif email_status in ("unresolved_recipients", "permanent_failure"):
        if not allow_unresolved:
            to_try = []
        else:
            # Per-recipient recovery: permanent refusal only excludes those specific refused IDs;
            # any other original target_ids now present in EMAIL_TO (not accepted/perm/uncertain) can be recovered.
            to_try = [
                rid for rid in target_ids
                if rid in id_map
                and rid not in accepted
                and rid not in perm
                and (allow_uncertain or rid not in uncertain)
            ]
    elif email_status in ("failed", "uncertain"):
        if email_status == "uncertain" and not allow_uncertain:
            to_try = []
        else:
            allowed_pool = set(retryable)
            if allow_uncertain:
                allowed_pool.update(uncertain)
            if not allowed_pool:
                # Only retry recipients still within the original target_ids scope
                allowed_pool = {rid for rid in target_ids if rid not in accepted and rid not in perm}
            to_try = [
                rid for rid in target_ids
                if rid in id_map and rid in allowed_pool and rid not in accepted and rid not in perm
            ]
    else:
        to_try = []

    # A per-address unknown result overrides stale pending/failed flags.
    if not allow_uncertain and uncertain:
        to_try = [rid for rid in to_try if rid not in uncertain]
        if not to_try and email_status in ("pending", "failed"):
            st["email_status"] = "uncertain"
            st["email_sent"] = False

    # If nothing can be attempted now because all remaining non-perm recipients are unresolved,
    # pause auto-retry (preserving perm & retryable records) instead of repeatedly rescheduling 'failed'.
    if not to_try and unresolved and not uncertain and email_status in ("pending", "failed"):
        st["email_status"] = "unresolved_recipients"
        st["email_sent"] = False
        st["email_error_type"] = "unresolved_recipient_ids"

    status_path.write_text(json.dumps(st, indent=2) + "\n", encoding="utf-8")
    return to_try, st


def mark_inflight(status_path: Path, attempting_ids: List[str]) -> Dict[str, Any]:
    raw = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}
    st = migrate_and_sanitize_status(raw)
    st["email_status"] = "uncertain"
    st["email_sent"] = False
    st["email_uncertain_ids"] = sorted(set(st.get("email_uncertain_ids") or []) | set(attempting_ids))
    st["email_attempt_started_at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    status_path.write_text(json.dumps(st, indent=2) + "\n", encoding="utf-8")
    return st


def record_result(
    status_path: Path,
    result_path: Optional[Path],
    rc: int,
    attempted_ids: List[str],
    current_secret_emails: List[str],
) -> Dict[str, Any]:
    """
    Merge send_email.py's redacted result JSON into delivery_status.json.
    Only marks email_status='sent' & email_sent=True when EVERY recipient in
    email_recipient_ids is confirmed accepted.
    """
    raw = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}
    st = migrate_and_sanitize_status(raw)
    res = json.loads(result_path.read_text(encoding="utf-8")) if (result_path and result_path.exists()) else {}

    id_map = {recipient_id(r): r for r in current_secret_emails}
    accepted = set(st.get("email_accepted_ids") or [])
    ref_retry = dict(st.get("email_refused_retryable_ids") or {})
    ref_perm = dict(st.get("email_refused_permanent_ids") or {})
    uncertain = set(st.get("email_uncertain_ids") or [])

    if res:
        for rid in res.get("accepted_ids") or []:
            accepted.add(rid)
            ref_retry.pop(rid, None)
            uncertain.discard(rid)
        for rid, info in (res.get("refused_retryable_ids") or {}).items():
            ref_retry[rid] = {"code": _extract_code(info, 450)}
            uncertain.discard(rid)
        for rid, info in (res.get("refused_permanent_ids") or {}).items():
            ref_perm[rid] = {"code": _extract_code(info, 550)}
            ref_retry.pop(rid, None)
            uncertain.discard(rid)
        for rid in res.get("uncertain_ids") or []:
            uncertain.add(rid)
            ref_retry.pop(rid, None)
        if res.get("error_type"):
            st["email_error_type"] = str(res["error_type"])
    elif rc == 0:
        for rid in attempted_ids:
            accepted.add(rid)
            ref_retry.pop(rid, None)
            uncertain.discard(rid)
    else:
        uncertain.update(attempted_ids)
        st["email_error_type"] = f"unexpected_send_email_exit_{rc}"

    target_ids = list(st.get("email_recipient_ids") or [])
    target_set = set(target_ids)
    accounted = accepted | set(ref_retry.keys()) | set(ref_perm.keys()) | uncertain
    unaccounted = target_set - accounted
    unresolved = sorted(rid for rid in unaccounted if rid not in id_map)
    remaining_pending = sorted(rid for rid in unaccounted if rid in id_map)

    st["email_accepted_ids"] = sorted(accepted)
    st["email_refused_retryable_ids"] = ref_retry
    st["email_refused_permanent_ids"] = ref_perm
    st["email_uncertain_ids"] = sorted(uncertain)
    st["email_unresolved_ids"] = unresolved

    if uncertain:
        st["email_status"] = "uncertain"
        st["email_sent"] = False
    elif ref_retry:
        st["email_status"] = "failed"
        st["email_sent"] = False
    elif ref_perm:
        st["email_status"] = "permanent_failure"
        st["email_sent"] = False
    elif unresolved:
        st["email_status"] = "unresolved_recipients"
        st["email_sent"] = False
        st["email_error_type"] = "unresolved_recipient_ids"
    elif remaining_pending:
        st["email_status"] = "failed"
        st["email_sent"] = False
    elif target_set and target_set.issubset(accepted):
        st["email_status"] = "sent"
        st["email_sent"] = True
        st.pop("email_error_type", None)
    else:
        st["email_status"] = "skipped"
        st["email_sent"] = False

    st = migrate_and_sanitize_status(st)
    status_path.write_text(json.dumps(st, indent=2) + "\n", encoding="utf-8")
    return st


def collect_targets(digests_root: Path, new_id: str = "") -> List[str]:
    """
    Collect newly produced report plus archived reports with auto-retryable
    (pending/failed) channels, after applying in-memory legacy migration so
    legacy records with unknown recipient scope are paused rather than retried.
    """
    targets: List[str] = []
    if new_id:
        targets.append(new_id)
    if digests_root.exists():
        for st_file in sorted(digests_root.glob("digest_*/delivery_status.json")):
            rid = st_file.parent.name
            if rid in targets:
                continue
            try:
                raw = json.loads(st_file.read_text(encoding="utf-8"))
                st = migrate_and_sanitize_status(raw, report_id=rid)
            except Exception:
                continue
            issue_st = st.get("issue_status", "skipped")
            email_st = st.get("email_status", "skipped")
            if issue_st in ("pending", "failed") or email_st in ("pending", "failed"):
                targets.append(rid)
    return targets


def audit_legacy(digests_root: Path) -> List[Dict[str, Any]]:
    """Read-only scan of delivery_status.json files for legacy plaintext fields or mixed-version conflicts."""
    findings: List[Dict[str, Any]] = []
    if not digests_root.exists():
        return findings
    for st_file in sorted(digests_root.glob("digest_*/delivery_status.json")):
        rid = st_file.parent.name
        try:
            raw = json.loads(st_file.read_text(encoding="utf-8"))
        except Exception:
            findings.append({"report_id": rid, "error": "invalid_json"})
            continue
        try:
            if not isinstance(raw, dict):
                raise ValueError("Invalid status object")
            migrated = migrate_and_sanitize_status(raw, report_id=rid)
        except (TypeError, ValueError, AttributeError):
            findings.append({"report_id": rid, "error": "invalid_status"})
            continue
        extra_keys = sorted(k for k in raw.keys() if k not in ALLOWED_STATUS_KEYS)
        if extra_keys or migrated.get("email_error_type") == "mixed_version_recipient_conflict":
            findings.append({
                "report_id": rid,
                "legacy_keys": extra_keys,
                "conflict": migrated.get("email_error_type") == "mixed_version_recipient_conflict",
                "migrated_status": migrated.get("email_status"),
            })
    return findings


def migrate_legacy_dir(digests_root: Path) -> int:
    """Explicit opt-in batch migration of legacy delivery_status.json files to schema v2."""
    changes = []
    if not digests_root.exists():
        return 0
    for st_file in sorted(digests_root.glob("digest_*/delivery_status.json")):
        rid = st_file.parent.name
        raw = json.loads(st_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"{rid}: invalid delivery status object")
        clean = migrate_and_sanitize_status(raw, report_id=rid)
        if clean != raw:
            changes.append((st_file, json.dumps(clean, indent=2) + "\n"))
    # Validate the whole batch before the first write.
    for path, data in changes:
        path.write_text(data, encoding="utf-8")
    return len(changes)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Manage schema-v2 delivery_status.json")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_aud = sub.add_parser("audit-legacy")
    p_aud.add_argument("--digests-root", required=True)

    p_mig = sub.add_parser("migrate-legacy")
    p_mig.add_argument("--digests-root", required=True)

    p_col = sub.add_parser("collect-targets")
    p_col.add_argument("--digests-root", required=True)
    p_col.add_argument("--new-id", default="")

    p_rev = sub.add_parser("resolve-revision")
    p_rev.add_argument("--digests-root", required=True)
    p_rev.add_argument("--base-id", required=True)
    p_rev.add_argument("--force", default="false")

    p_init = sub.add_parser("init-status")
    p_init.add_argument("--status-file", required=True)
    p_init.add_argument("--report-id", required=True)
    p_init.add_argument("--open-issue", default="true")

    p_sel = sub.add_parser("select-attempts")
    p_sel.add_argument("--status-file", required=True)
    p_sel.add_argument("--allow-uncertain", default="false")
    p_sel.add_argument("--allow-unresolved", default="false")

    p_inf = sub.add_parser("mark-inflight")
    p_inf.add_argument("--status-file", required=True)
    p_inf.add_argument("--attempt-ids", required=True)

    p_rec = sub.add_parser("record-result")
    p_rec.add_argument("--status-file", required=True)
    p_rec.add_argument("--result-file", default="")
    p_rec.add_argument("--rc", type=int, required=True)
    p_rec.add_argument("--attempt-ids", required=True)

    args = parser.parse_args(argv)

    if args.cmd == "audit-legacy":
        print(json.dumps(audit_legacy(Path(args.digests_root)), indent=2))
        return 0

    if args.cmd == "migrate-legacy":
        print(migrate_legacy_dir(Path(args.digests_root)))
        return 0

    if args.cmd == "collect-targets":
        print(",".join(collect_targets(Path(args.digests_root), args.new_id.strip())))
        return 0

    if args.cmd == "resolve-revision":
        rid = resolve_revision(
            Path(args.digests_root),
            args.base_id.strip(),
            args.force.strip().lower() == "true",
        )
        print(rid)
        return 0

    if args.cmd == "init-status":
        smtp_ready = bool(
            os.environ.get("SMTP_HOST", "").strip()
            and os.environ.get("SMTP_USER", "").strip()
            and os.environ.get("SMTP_PASS", "").strip()
        )
        init_status(
            Path(args.status_file),
            args.report_id.strip(),
            args.open_issue.strip().lower() == "true",
            current_secret_emails_from_env(),
            smtp_ready,
        )
        return 0

    if args.cmd == "select-attempts":
        to_try, _ = select_attempts(
            Path(args.status_file),
            current_secret_emails_from_env(),
            allow_uncertain=args.allow_uncertain.strip().lower() == "true",
            allow_unresolved=args.allow_unresolved.strip().lower() == "true",
        )
        print(",".join(to_try))
        return 0

    if args.cmd == "mark-inflight":
        ids = [x.strip() for x in args.attempt_ids.split(",") if x.strip()]
        mark_inflight(Path(args.status_file), ids)
        return 0

    if args.cmd == "record-result":
        ids = [x.strip() for x in args.attempt_ids.split(",") if x.strip()]
        res_path = Path(args.result_file) if args.result_file.strip() else None
        record_result(
            Path(args.status_file),
            res_path,
            args.rc,
            ids,
            current_secret_emails_from_env(),
        )
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
