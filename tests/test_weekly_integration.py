"""Offline contract tests for LabWeeklyLiteratureDigest -> weekly_digest and the mail adapter."""
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import fetch_candidates as harvest
from scripts import send_email as mail


class Integration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.batch = self.root / "weekly"
        self.data = self.root / "data"
        self.state = self.data / "digests"
        self.weekly = ROOT / "weekly_digest" / "scripts"
        settings = patch.dict(os.environ, {"SMTP_USER": "bot@example.org", "SMTP_PASS": "offline",
                                          "SMTP_HOST": "smtp.invalid", "SMTP_PORT": "465",
                                          "EMAIL_FROM": "", "EMAIL_TO": "a@example.org,b@example.org"})
        settings.start()
        self.addCleanup(settings.stop)

    def collect(self, export=True, dry=False, fmt="md"):
        out = self.data / "candidates"
        args = ["--output-dir", str(out), "--output-format", fmt, "--min-score", "0",
                "--apis", "crossref", "--seen-db", str(out / "seen_keys.txt")]
        if export:
            args.extend(["--digest-export", str(self.batch)])
        if dry:
            args.append("--dry-run")
        row = harvest.CandidatePaper("10.1234/lwd", "Example study", "Journal", "2026-01-01",
                                     "A sample abstract.", "https://example.org/article",
                                     sources=["crossref"], pmid="100")
        with patch.object(harvest, "fetch_crossref", return_value=[row]), patch.object(
                harvest, "setup_logger", return_value=logging.getLogger("offline")), patch(
                "urllib.request.urlopen", side_effect=AssertionError("offline")):
            self.assertEqual(harvest.main(args), 0)

    def run_script(self, script, *args):
        proc = subprocess.run([sys.executable, "-B", str(script), *map(str, args)], cwd=self.root,
                              capture_output=True, text=True, encoding="utf8", errors="replace")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def enqueue(self, n):
        self.run_script(self.weekly / "ingest_lab_weekly_literature_digest.py", "--batch", self.batch, "--root", self.data, "--run-id", n)
        self.assertEqual((self.state / "lab_weekly_literature_digest_run_id.txt").read_text().strip(), str(n))
        return json.loads((self.state / "pending_queue.json").read_text(encoding="utf8"))

    def test_legacy_and_preview(self):
        self.collect(dry=True)
        self.assertFalse(self.batch.exists())
        self.collect(export=False)
        self.assertFalse(self.batch.exists())
        self.assertFalse(self.state.exists())
        self.assertTrue(list(self.data.rglob("candidates_*.md")))

    def test_md_only_ingest_report_and_mail_preview(self):
        self.collect()
        self.assertFalse(list((self.data / "candidates").glob("*.jsonl")))
        self.assertEqual(len(self.enqueue(123)), 1)
        dest = self.root / "report"
        self.run_script(self.weekly / "run_digest_pipeline.py", "--candidates", self.state / "lab_weekly_literature_digest_input.jsonl",
                        "--mock-agents", "--no-fetch-methods", "--output-dir", dest)
        self.assertTrue((dest / "digest.html").is_file())
        result = self.run_script(ROOT / "scripts/send_email.py", "--md", dest / "digest.md",
                                 "--html", dest / "digest.html", "--subject", "Test", "--dry-run")
        self.assertIn("recipient_count=2", result)
        self.assertNotIn("@example.org", result)

    def test_seen_only_batch_preserves_queue(self):
        self.collect(fmt="jsonl")
        candidate = next((self.data / "candidates").glob("candidates_*.jsonl"))
        self.assertEqual(candidate.read_bytes(), (self.batch / "input.jsonl").read_bytes())
        queue = self.enqueue(1)
        self.assertEqual(len(queue), 1)
        self.collect()
        self.assertEqual((self.batch / "input.jsonl").read_bytes(), b"")
        self.assertEqual(self.enqueue(2), queue)
        self.assertEqual((self.state / "lab_weekly_literature_digest_input.jsonl").read_bytes(), b"")

    def test_report_api(self):
        with patch.object(mail, "send_via_smtp", return_value=(0, {"status": "sent"})) as send:
            rc, result = mail.send_report("Test", "Summary", recipients=["a@example.org","A@example.org",
                                                                       "b@example.org"])
            self.assertEqual(rc, 0)
            send.assert_called_once()
            msg, targets = send.call_args.args[:2]
            self.assertEqual(targets, ["a@example.org", "b@example.org"])
            self.assertNotIn("@example.org", str(msg["To"]))
            self.assertIsNone(msg["Bcc"])

    def test_no_unintended_fallback(self):
        with patch.object(mail, "send_via_smtp") as send:
            with self.assertRaises(ValueError):
                mail.send_report("Test", "Summary", recipients=[])
            rc, result = mail.send_report("Test", "Summary", dry_run=True)
            self.assertEqual(rc, 0)
            self.assertNotIn("@", json.dumps(result))
            send.assert_not_called()

    def test_native_report_delivered_once(self):
        from scripts import mail_triage
        tag = "2026-W11_20260309"
        folder = self.data / "triage" / tag
        folder.mkdir(parents=True)
        (folder / "digest.md").write_text("Original report", encoding="utf8")
        ids = [mail.recipient_id(x) for x in ["a@example.org", "b@example.org"]]
        result = dict(status="sent", accepted_ids=ids, refused_retryable_ids={},
                      refused_permanent_ids={}, uncertain_ids=[], error_type="")
        with patch.object(mail_triage, "checkpoint") as save, patch.object(
                mail, "send_via_smtp", return_value=(0, result)) as smtp:
            self.assertEqual(mail_triage.deliver(self.data, tag), 0)
            self.assertEqual(mail_triage.deliver(self.data, tag), 0)
            smtp.assert_called_once()
            self.assertEqual(save.call_count, 2)
        status = next(self.data.rglob("delivery_status.json")).read_text()
        self.assertNotIn("@example.org", status)
        self.assertEqual(json.loads(status)["email_status"], "sent")
