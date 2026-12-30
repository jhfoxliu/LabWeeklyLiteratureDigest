"""Stage a single LabWeeklyLiteratureDigest batch in the data checkout. The workflow commits on success."""
import argparse
import shutil
from pathlib import Path

import run_digest_pipeline
from upgrade_data import upgrade


def ingest(root, batch, run_id):
    if not run_id.isascii() or not run_id.isdigit():
        raise ValueError("Expected a numeric Actions run ID")
    source, links = batch / "input.jsonl", batch / "links.json"
    if not source.is_file() or not links.is_file():
        raise FileNotFoundError("Incomplete weekly export")
    state = root / "digests"
    state.mkdir(parents=True, exist_ok=True)
    print(upgrade(root, apply=True, once=True))
    rc = run_digest_pipeline.main([
        "--enqueue-only", "--candidates", str(source), "--identity-links", str(links),
        "--reviewed-db", str(state / "reviewed_papers.json"),
        "--pending-queue", str(state / "pending_queue.json"),
        "--quarantined-db", str(state / "quarantined_papers.json"),
    ])
    if rc:
        raise RuntimeError("Could not enqueue weekly batch")
    shutil.copyfile(source, state / "lab_weekly_literature_digest_input.jsonl")
    (state / "lab_weekly_literature_digest_run_id.txt").write_text(run_id + "\n", encoding="ascii")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--batch", required=True, type=Path)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    ingest(args.root, args.batch, args.run_id)
