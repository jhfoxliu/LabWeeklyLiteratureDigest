#!/usr/bin/env python3
"""
LabWeeklyLiteratureDigest — Lightweight Maintenance & Cache Cleanup Script (Pure Python 3.9+ stdlib)

Features:
1. Removes expired candidate artifacts (candidates_*.jsonl/.md/.csv, run_summary_*.json) by retention days,
   automatically protecting latest.* pointer files and seen_keys.txt;
2. Trims seen_keys.txt to the newest max_lines entries to prevent unbounded growth;
3. Cleans expired log files and temporary cache files (*.tmp / *.bak / *.log.*);
4. Enforces a directory size cap (FIFO cleanup of oldest files when exceeding --max-total-mb);
5. Checks disk usage (default 75% warning / 90% non-zero exit alert);
6. Supports --dry-run mode for both VPS cron/systemd and GitHub Actions.

Examples:
  python3 housekeeper.py --candidates-dir ./candidates --logs-dir ./logs --retain-days 60 --dry-run
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

PROTECTED_NAMES = {
    "seen_keys.txt",
    "vendor_new.jsonl",
    "vendor_all.jsonl",
    "published_run.txt",
    "latest.jsonl",
    "latest.md",
    "latest.csv",
    "latest_summary.json",
    ".gitkeep",
}


def setup_logger(level_name: str) -> logging.Logger:
    logger = logging.getLogger("lab_weekly_literature_digest.housekeeper")
    logger.setLevel(getattr(logging, level_name.upper(), logging.INFO))
    for h in list(logger.handlers):
        h.close()
        logger.removeHandler(h)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%Y-%m-%d %H:%M:%S")
    )
    logger.addHandler(handler)
    return logger


def iter_files(root: Path) -> Iterable[Path]:
    if not root.exists():
        return []
    return (p for p in root.rglob("*") if p.is_file())


def dir_size_bytes(root: Path) -> int:
    return sum(p.stat().st_size for p in iter_files(root))


ARCHIVE = re.compile(r"(?:candidates|run_summary)_[0-9]{8}_([0-9]{8})\.(?:jsonl|csv|md|json)")


def archive_time(path: Path) -> float:
    # A fresh Git checkout resets mtimes. Use the recorded batch end day.
    match = ARCHIVE.fullmatch(path.name)
    if match:
        try:
            day = dt.datetime.strptime(match[1], "%Y%m%d")
            return day.replace(tzinfo=dt.timezone.utc).timestamp()
        except ValueError:
            pass
    return path.stat().st_mtime


def prune_old_files(
    root: Path,
    retain_days: int,
    dry_run: bool,
    logger: logging.Logger,
    protected: Sequence[str] = tuple(PROTECTED_NAMES),
    *,
    archives_only: bool = True,
) -> Tuple[int, int]:
    """Delete unprotected files older than retain_days; returns (deleted_count, freed_bytes)."""
    if not root.exists() or retain_days <= 0:
        return 0, 0

    cutoff = time.time() - retain_days * 86400
    protected_set = set(protected)
    removed_count = 0
    freed_bytes = 0

    for f in sorted(iter_files(root), key=lambda p: p.stat().st_mtime):
        if archives_only and (f.parent != root or not ARCHIVE.fullmatch(f.name)):
            continue
        if f.name in protected_set:
            continue
        stat = f.stat()
        modified = archive_time(f)
        if modified < cutoff:
            age_days = (time.time() - modified) / 86400
            if dry_run:
                logger.info("[dry-run] Would delete expired file (%.1fd): %s (%d B)", age_days, f, stat.st_size)
            else:
                f.unlink(missing_ok=True)
                logger.info("Deleted expired file (%.1fd): %s (%d B)", age_days, f, stat.st_size)
            removed_count += 1
            freed_bytes += stat.st_size

    return removed_count, freed_bytes


def enforce_dir_quota(
    root: Path,
    max_total_mb: float,
    dry_run: bool,
    logger: logging.Logger,
) -> Tuple[int, int]:
    """When directory size exceeds max_total_mb, prune unprotected files oldest-first (FIFO)."""
    if not root.exists() or max_total_mb <= 0:
        return 0, 0

    limit_bytes = int(max_total_mb * 1024 * 1024)
    current = dir_size_bytes(root)
    if current <= limit_bytes:
        return 0, 0

    logger.warning(
        "Directory %s is %.2f MiB (limit %.2f MiB); starting FIFO pruning",
        root,
        current / (1024 * 1024),
        max_total_mb,
    )
    removed_count = 0
    freed_bytes = 0

    candidates = [
        f for f in iter_files(root) if f.parent == root and ARCHIVE.fullmatch(f.name)
    ]
    candidates.sort(key=archive_time)

    for f in candidates:
        if current <= limit_bytes:
            break
        size = f.stat().st_size
        if dry_run:
            logger.info("[dry-run] Would prune over-quota file: %s (%d B)", f, size)
        else:
            f.unlink(missing_ok=True)
            logger.info("Pruned over-quota file: %s (%d B)", f, size)
        current -= size
        removed_count += 1
        freed_bytes += size

    return removed_count, freed_bytes


def trim_seen_db(
    seen_db: Path,
    max_lines: int,
    dry_run: bool,
    logger: logging.Logger,
) -> int:
    """Keep the newest deduplicated max_lines entries in seen_keys.txt to prevent unbounded growth."""
    if not seen_db.exists() or max_lines <= 0:
        return 0

    raw_lines = [
        line.strip()
        for line in seen_db.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    # Reverse-deduplicate to preserve the newest occurrence order
    deduped_rev: List[str] = []
    seen = set()
    for key in reversed(raw_lines):
        if key not in seen:
            seen.add(key)
            deduped_rev.append(key)
    deduped = list(reversed(deduped_rev))

    trimmed = deduped[-max_lines:]
    dropped = len(raw_lines) - len(trimmed)
    if dropped <= 0:
        return 0

    if dry_run:
        logger.info("[dry-run] Would trim seen_db: %d -> %d entries (dropping %d)", len(raw_lines), len(trimmed), dropped)
    else:
        seen_db.write_text("\n".join(trimmed) + ("\n" if trimmed else ""), encoding="utf-8")
        logger.info("Trimmed seen_db: %d -> %d entries (dropped %d)", len(raw_lines), len(trimmed), dropped)
    return dropped


def check_disk_watermark(
    target_path: Path,
    warn_pct: float,
    crit_pct: float,
    logger: logging.Logger,
) -> int:
    """Check partition disk usage; returns 0=OK, 1=warning/critical."""
    probe = target_path if target_path.exists() else Path.cwd()
    usage = shutil.disk_usage(probe)
    used_pct = (usage.used / usage.total) * 100.0 if usage.total > 0 else 0.0
    free_gb = usage.free / (1024 ** 3)
    if used_pct >= crit_pct:
        logger.error("Disk usage CRITICAL: %.1f%% used (%.2f GiB free, threshold %.0f%%)", used_pct, free_gb, crit_pct)
        return 1
    if used_pct >= warn_pct:
        logger.warning("Disk usage WARNING: %.1f%% used (%.2f GiB free, threshold %.0f%%)", used_pct, free_gb, warn_pct)
        return 0
    logger.info("Disk usage OK: %.1f%% used (%.2f GiB free)", used_pct, free_gb)
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="LabWeeklyLiteratureDigest Maintenance & Cache Cleanup Script")
    parser.add_argument("--candidates-dir", default="candidates", help="Candidate pool directory (default: candidates)")
    parser.add_argument("--logs-dir", default="logs", help="Log directory (default: logs)")
    parser.add_argument("--seen-db", default="candidates/seen_keys.txt", help="Path to historical dedup database (seen_keys.txt)")
    parser.add_argument("--retain-days", type=int, default=60, help="Retention days for candidate files (default: 60)")
    parser.add_argument("--log-retain-days", type=int, default=14, help="Retention days for log files (default: 14)")
    parser.add_argument("--max-total-mb", type=float, default=100.0, help="Max candidate directory size in MiB (default: 100)")
    parser.add_argument("--max-seen-keys", type=int, default=50000, help="Max entries to retain in seen_keys.txt (default: 50000)")
    parser.add_argument("--disk-warn-pct", type=float, default=75.0, help="Disk warning threshold percentage (default: 75)")
    parser.add_argument("--disk-crit-pct", type=float, default=90.0, help="Disk critical alert threshold percentage (default: 90)")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    parser.add_argument("--dry-run", action="store_true", help="Print planned deletions without removing files")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    logger = setup_logger(args.log_level)

    cand_dir = Path(args.candidates_dir)
    logs_dir = Path(args.logs_dir)
    seen_db = Path(args.seen_db)

    logger.info(
        "Starting housekeeping | candidates=%s (retain=%dd, cap=%.0fMiB) | logs=%s (retain=%dd) | dry_run=%s",
        cand_dir,
        args.retain_days,
        args.max_total_mb,
        logs_dir,
        args.log_retain_days,
        args.dry_run,
    )

    c_cnt, c_bytes = prune_old_files(cand_dir, args.retain_days, args.dry_run, logger)
    l_cnt, l_bytes = prune_old_files(logs_dir, args.log_retain_days, args.dry_run, logger, protected=(), archives_only=False)
    q_cnt, q_bytes = enforce_dir_quota(cand_dir, args.max_total_mb, args.dry_run, logger)
    dropped_keys = trim_seen_db(seen_db, args.max_seen_keys, args.dry_run, logger)

    total_files = c_cnt + l_cnt + q_cnt
    total_mb = (c_bytes + l_bytes + q_bytes) / (1024 * 1024)
    logger.info(
        "Housekeeping summary | removed_files=%d (freed %.2f MiB) | trimmed_seen_keys=%d | timestamp=%s",
        total_files,
        total_mb,
        dropped_keys,
        dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )

    return check_disk_watermark(cand_dir, args.disk_warn_pct, args.disk_crit_pct, logger)


if __name__ == "__main__":
    raise SystemExit(main())