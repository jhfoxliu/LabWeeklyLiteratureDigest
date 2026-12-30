#!/usr/bin/env python3
"""
LabWeeklyLiteratureDigest — Optional SMTP Email Sender (Pure Python Stdlib)

Sends the rendered weekly digest (plain-text Markdown + HTML alternative) to one or more
recipients using standard SMTP (STARTTLS on port 587 or implicit SSL on port 465).

Privacy:
  - Plaintext recipient addresses are NEVER written to --result-json or stdout/stderr logs.
  - Per-recipient tracking uses opaque SHA-256 IDs (`rcpt_<12hex>`) and numeric SMTP codes only.

Exit codes:
  0 — All recipients accepted by SMTP server.
  1 — Retryable delivery failure (4xx refusal, or pre-send connect/TLS/auth error before DATA).
  2 — Invalid CLI arguments / missing files / configuration error.
  3 — Permanent delivery failure only (5xx recipient/sender/data refusal; do not auto-retry).
  4 — Uncertain outcome (TLS/timeout/disconnect during send_message/DATA; server may have accepted).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import smtplib
import socket
import ssl
import sys
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def recipient_id(email: str) -> str:
    """Deterministic opaque recipient identifier (no plaintext email stored in repo/logs)."""
    norm = (email or "").strip().lower()
    return f"rcpt_{hashlib.sha256(norm.encode('utf-8')).hexdigest()[:12]}"


def build_email_message(
    subject: str,
    sender: str,
    recipients: List[str],
    md_text: str,
    html_text: Optional[str] = None,
) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["Date"] = formatdate(localtime=True)
    # Use the sender domain so Message-ID does not disclose the runner hostname.
    domain = next((a.domain for a in msg["From"].addresses if a.domain), None)
    msg["Message-ID"] = make_msgid(domain=domain or "localhost")
    if len(recipients) == 1:
        msg["To"] = recipients[0]
    else:
        # Keep group members out of the serialized message, including drafts.
        msg["To"] = "Undisclosed recipients:;"
    msg.set_content(md_text, subtype="plain", charset="utf-8")
    if html_text:
        msg.add_alternative(html_text, subtype="html", charset="utf-8")
    return msg


def _classify_refusals(refused: Dict[str, Tuple[int, Any]]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Classify refused recipients by opaque recipient_id and numeric SMTP code only (no raw response/email)."""
    retryable: Dict[str, Dict[str, Any]] = {}
    permanent: Dict[str, Dict[str, Any]] = {}
    for addr, info in (refused or {}).items():
        if isinstance(info, (tuple, list)) and len(info) >= 1:
            try:
                code = int(info[0])
            except Exception:
                code = 550
        else:
            code = 550
        rid = recipient_id(addr)
        entry = {"code": code}
        if 400 <= code < 500:
            retryable[rid] = entry
        else:
            permanent[rid] = entry
    return retryable, permanent


def send_via_smtp(
    msg: EmailMessage,
    recipients: List[str],
    smtp_host: str,
    smtp_port: int,
    smtp_user: str,
    smtp_pass: str,
) -> Tuple[int, Dict[str, Any]]:
    """Send message over SMTP (465 SSL or 587 STARTTLS) and return (exit_code, redacted_result_dict)."""
    ctx = ssl.create_default_context()
    rcpt_ids = [recipient_id(r) for r in recipients]
    result: Dict[str, Any] = {
        "status": "failed_retryable",
        "accepted_ids": [],
        "refused_retryable_ids": {},
        "refused_permanent_ids": {},
        "uncertain_ids": [],
        "error_type": "",
    }
    server: Any = None
    in_send = False
    sent_completed = False
    refused: Dict[str, Any] = {}

    try:
        if smtp_port == 465:
            server = smtplib.SMTP_SSL(smtp_host, smtp_port, context=ctx, timeout=30)
        else:
            server = smtplib.SMTP(smtp_host, smtp_port, timeout=30)

        if hasattr(server, "__enter__"):
            server.__enter__()

        if smtp_port != 465:
            server.ehlo()
            server.starttls(context=ctx)
            server.ehlo()
        server.login(smtp_user, smtp_pass)

        in_send = True
        # An empty To group is for display only. Always supply the SMTP envelope.
        refused = server.send_message(msg, to_addrs=recipients) or {}
        in_send = False
        sent_completed = True

    except smtplib.SMTPRecipientsRefused as exc:
        in_send = False
        ref_retry, ref_perm = _classify_refusals(exc.recipients or {})
        result["refused_retryable_ids"] = ref_retry
        result["refused_permanent_ids"] = ref_perm
        result["error_type"] = "SMTPRecipientsRefused"
        if ref_retry:
            result["status"] = "failed_retryable"
            return 1, result
        result["status"] = "failed_permanent"
        return 3, result

    except (smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as exc:
        in_send = False
        code = int(getattr(exc, "smtp_code", 450) or 450)
        result["error_type"] = f"{type(exc).__name__}_{code}"
        if 400 <= code < 500:
            result["refused_retryable_ids"] = {rid: {"code": code} for rid in rcpt_ids}
            result["status"] = "failed_retryable"
            return 1, result
        result["refused_permanent_ids"] = {rid: {"code": code} for rid in rcpt_ids}
        result["status"] = "failed_permanent"
        return 3, result

    except (
        ssl.SSLError,
        smtplib.SMTPServerDisconnected,
        TimeoutError,
        socket.timeout,
        OSError,
        smtplib.SMTPException,
    ) as exc:
        result["error_type"] = type(exc).__name__
        if in_send:
            # Any transport/TLS/timeout error during send_message/DATA has uncertain delivery outcome
            result["uncertain_ids"] = list(rcpt_ids)
            result["status"] = "uncertain"
            return 4, result
        # Failure occurred strictly before send_message/DATA: definitively not delivered
        result["refused_retryable_ids"] = {rid: {"code": 0} for rid in rcpt_ids}
        result["status"] = "failed_retryable"
        return 1, result

    finally:
        # Close/QUIT in an isolated block so a QUIT timeout never wipes out a confirmed send_message result
        if server is not None:
            try:
                if hasattr(server, "__exit__"):
                    server.__exit__(None, None, None)
                elif hasattr(server, "quit"):
                    server.quit()
            except Exception as close_exc:
                if sent_completed:
                    print(
                        f"WARNING: SMTP session close/QUIT failed after confirmed send_message ({type(close_exc).__name__}); preserving confirmed delivery result.",
                        file=sys.stderr,
                    )

    ref_retry, ref_perm = _classify_refusals(refused)
    refused_norm = {a.strip().lower() for a in refused.keys()}
    accepted_ids = [recipient_id(r) for r in recipients if r.strip().lower() not in refused_norm]
    result["accepted_ids"] = accepted_ids
    result["refused_retryable_ids"] = ref_retry
    result["refused_permanent_ids"] = ref_perm

    if not ref_retry and not ref_perm:
        result["status"] = "sent"
        return 0, result
    if ref_retry:
        result["status"] = "partial_retryable" if accepted_ids else "failed_retryable"
        return 1, result
    result["status"] = "partial_permanent" if accepted_ids else "failed_permanent"
    return 3, result


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Send LabWeeklyLiteratureDigest via SMTP")
    parser.add_argument("--md", required=True, help="Path to digest.md")
    parser.add_argument("--html", help="Optional path to digest.html")
    parser.add_argument("--subject", required=True, help="Email subject line")
    parser.add_argument("--to", default=os.environ.get("EMAIL_TO", ""), help="Comma-separated recipient emails (defaults to EMAIL_TO secret or SMTP_USER)")
    parser.add_argument("--from-addr", default=os.environ.get("EMAIL_FROM", ""), help="Sender email address (defaults to EMAIL_FROM secret or SMTP_USER)")
    parser.add_argument("--smtp-host", default=os.environ.get("SMTP_HOST", ""), help="SMTP server hostname")
    parser.add_argument("--smtp-port", type=int, default=int(os.environ.get("SMTP_PORT") or 587), help="SMTP port (587 STARTTLS or 465 SSL)")
    parser.add_argument("--smtp-user", default=os.environ.get("SMTP_USER", ""), help="SMTP username")
    parser.add_argument("--smtp-pass", default=os.environ.get("SMTP_PASS", ""), help="SMTP password or app password")
    parser.add_argument("--result-json", help="Optional path to write redacted per-recipient delivery result JSON (no plaintext emails)")
    parser.add_argument("--dry-run", action="store_true", help="Build message and print summary without connecting to SMTP")
    args = parser.parse_args(argv)

    raw_to = args.to.strip() or args.smtp_user.strip()
    recipients = []
    seen = set()
    for value in raw_to.split(","):
        address = value.strip()
        if address and recipient_id(address) not in seen:
            seen.add(recipient_id(address))
            recipients.append(address)
    if not recipients:
        print("ERROR: No recipient email addresses provided (--to, EMAIL_TO secret, or SMTP_USER secret).", file=sys.stderr)
        return 2

    md_path = Path(args.md)
    if not md_path.exists():
        print(f"ERROR: Markdown digest not found: {md_path}", file=sys.stderr)
        return 2
    md_text = md_path.read_text(encoding="utf-8")

    html_text: Optional[str] = None
    if args.html:
        html_path = Path(args.html)
        if html_path.exists():
            html_text = html_path.read_text(encoding="utf-8")

    sender = args.from_addr.strip() or args.smtp_user.strip()
    if not sender:
        print("ERROR: Sender email missing (--from-addr, EMAIL_FROM secret, or SMTP_USER secret).", file=sys.stderr)
        return 2

    msg = build_email_message(
        subject=args.subject,
        sender=sender,
        recipients=recipients,
        md_text=md_text,
        html_text=html_text,
    )

    if args.dry_run:
        rids = [recipient_id(r) for r in recipients]
        print(f"[dry-run] Built email: subject={args.subject!r}, recipient_count={len(rids)}, recipient_ids={rids}, html={bool(html_text)}")
        return 0

    if not args.smtp_host or not args.smtp_user or not args.smtp_pass:
        print("ERROR: SMTP_HOST, SMTP_USER, and SMTP_PASS are required to send email.", file=sys.stderr)
        return 2

    rc, res = send_via_smtp(
        msg=msg,
        recipients=recipients,
        smtp_host=args.smtp_host,
        smtp_port=args.smtp_port,
        smtp_user=args.smtp_user,
        smtp_pass=args.smtp_pass,
    )
    if args.result_json:
        rp = Path(args.result_json)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if rc == 0:
        print(f"OK: Sent weekly digest email to {len(res['accepted_ids'])} recipient(s) ({res['accepted_ids']}) via {args.smtp_host}:{args.smtp_port}")
    else:
        print(
            f"SMTP outcome={res['status']} (rc={rc}): accepted_ids={res['accepted_ids']}, "
            f"retryable_ids={list(res['refused_retryable_ids'].keys())}, "
            f"permanent_ids={list(res['refused_permanent_ids'].keys())}, "
            f"uncertain_ids={res['uncertain_ids']}"
            + (f" ({res['error_type']})" if res["error_type"] else ""),
            file=sys.stderr,
        )
    return rc


def send_report(subject: str, markdown: str, html: Optional[str] = None, *,
                recipients: Optional[List[str]] = None, dry_run: bool = False):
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
    targets: Dict[str, str] = {}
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
