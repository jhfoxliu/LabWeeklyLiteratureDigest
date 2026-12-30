"""SMTP interface shared by LabWeeklyLiteratureDigest reports and the weekly delivery workflow."""
import os
import sys
from pathlib import Path

if __name__ == "__main__" or not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from weekly_digest.scripts.send_email import (
    build_email_message, main, recipient_id, send_via_smtp,
)


def send_report(subject: str, markdown: str, html: str | None = None, *,
                recipients: list[str] | None = None, dry_run: bool = False):
    """Send a rendered report using environment configuration. Return (exit_code, redacted_result)."""
    user = os.environ.get("SMTP_USER", "").strip()
    sender = os.environ.get("EMAIL_FROM", "").strip() or user
    host = os.environ.get("SMTP_HOST", "").strip()
    password = os.environ.get("SMTP_PASS", "")
    port = int(os.environ.get("SMTP_PORT") or 587)
    if recipients is None:
        recipients = (os.environ.get("EMAIL_TO", "").strip() or user).split(",")
    if isinstance(recipients, str):
        raise ValueError("Pass recipients as a list")
    targets = {}
    for raw in recipients:
        addr = raw.strip()
        if not addr:
            continue
        if any(c.isspace() or c in ",;<>" for c in addr) or addr.count("@") != 1 or not all(addr.split("@")):
            raise ValueError("Expected a plain recipient address")
        targets.setdefault(recipient_id(addr), addr)
    if not targets or not sender or not subject.strip():
        raise ValueError("Sender, recipients and subject are required")
    addresses = list(targets.values())
    msg = build_email_message(subject, sender, addresses, markdown, html)
    if dry_run:
        return 0, {"status": "dry_run", "recipient_ids": list(targets)}
    if not (host and user and password) or port not in (465, 587):
        raise ValueError("Configure SMTP_HOST, SMTP_USER, SMTP_PASS and port 465 or 587")
    return send_via_smtp(msg, addresses, host, port, user, password)


if __name__ == "__main__":
    raise SystemExit(main())
