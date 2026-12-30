"""Deliver a published LabWeeklyLiteratureDigest triage report without running another review."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

if __package__:
    from .send_email import recipient_id, send_report
    from . import delivery_state as ds
else:
    from send_email import recipient_id, send_report
    import delivery_state as ds


def checkpoint(root, path):
    def git(*args):
        return subprocess.run(["git", *args], cwd=root, check=True)
    git("add", "--", str(path.relative_to(root)))
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=root).returncode:
        git("commit", "-m", "chore(mail): update triage delivery state")
        git("push", "origin", "data/harvester")


def deliver(root, tag):
    if not re.fullmatch(r"[0-9]{4}-W[0-9]{2}_[0-9]{8}", tag):
        raise ValueError("Invalid triage run tag")
    if not all(os.getenv(k, "").strip() for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASS")):
        raise ValueError("Missing SMTP configuration")
    report = root / "triage" / tag
    md = (report / "digest.md").read_text(encoding="utf-8")
    html = report / "digest.html"
    body = html.read_text(encoding="utf-8") if html.is_file() else None
    key = "lwd_" + hashlib.sha256(md.encode()).hexdigest()[:24]
    folder = root / "triage_mail" / key
    folder.mkdir(parents=True, exist_ok=True)
    status = folder / "delivery_status.json"
    emails = ds.current_secret_emails_from_env()
    if not emails:
        raise ValueError("No recipients")
    ds.init_status(status, key, False, emails, True)
    attempts, state = ds.select_attempts(status, emails)
    if not attempts:
        print("Triage mail status:", state["email_status"])
        return 0 if state["email_status"] == "sent" else 4
    recipients = [x for x in emails if recipient_id(x) in attempts]
    subject = f"[LabWeeklyLiteratureDigest] Literature Triage ({tag})"
    send_report(subject, md, body, recipients=recipients, dry_run=True)
    ds.mark_inflight(status, attempts)
    checkpoint(root, status)
    rc, result = send_report(subject, md, body, recipients=recipients)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "result.json"
        path.write_text(json.dumps(result), encoding="utf8")
        state = ds.record_result(status, path, rc, attempts, emails)
    checkpoint(root, status)
    print("Triage mail status:", state["email_status"])
    return rc or (0 if state["email_status"] == "sent" else 1)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("--tag", required=True)
    args = cli.parse_args()
    raise SystemExit(deliver(args.root, args.tag))
