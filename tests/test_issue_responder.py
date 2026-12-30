"""Verify human feedback with real Markdown renderers and offline GitHub fixtures."""
import os
import copy
from html import unescape
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from pyrage import x25519

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from private_store import FeedbackStore, open_bytes
import issue_responder as ir
import run_triage_pipeline
import run_digest_pipeline
import validate_digest
import validate_triage


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, {"FEEDBACK_PRIVATE_KEY": str(x25519.Identity.generate())}))
        self.actor = {"login": "reviewer", "id": 42, "type": "User"}
        self.repo = "reviewer/papers"
        self.issue = self.publish(False)
        self.history = self.root / "feedback/encrypted"
        self.export = self.root / "feedback/current.jsonl.age"

    def publish(self, weekly, freeze=True):
        if weekly:
            channel, tag, number = "digests", "digest_002", 15
            stages = run_digest_pipeline.build_mock_digest_data()
            renderer = validate_digest
            title = f"[LabWeeklyLiteratureDigest] Literature Report ({tag})"
            label = "weekly-digest"
        else:
            channel, tag, number = "triage", "2026-W52_20261225", 11
            stages = run_triage_pipeline.build_mock_triage_data()
            renderer = validate_triage
            title = f"[Triage Digest] LabWeeklyLiteratureDigest Wet-Lab Tech Radar ({tag})"
            label = "triage-digest"
        folder = self.root / channel / tag
        folder.mkdir(parents=True, exist_ok=True)
        stages[0].reverse()
        for name, data in zip(("01_pitches", "02_critiques", "03_rebuttals", "04_verdict"), stages):
            (folder / (name + ".json")).write_text(json.dumps(data), encoding="utf8")
        md = renderer.render_digest(folder)
        (folder / "digest.md").write_text(md, encoding="utf8")
        if weekly:
            (folder / "delivery_status.json").write_text(json.dumps({"issue_number": str(number)}))
            md += "\n---\n_Weekly Digest Notification: @reader_\n"
        (folder / "body.md").write_text(md, encoding="utf8")
        if freeze:
            ir.snapshot(self.root, folder, number, folder / "body.md")
        return dict(number=number, title=title, user={"login": "github-actions[bot]"},
                    labels=[{"name": label}], body=md, url=f"https://api.github.com/repos/{self.repo}/issues/{number}")

    def event(self, body, cid=101):
        return dict(action="created", repository=dict(full_name=self.repo, owner={"id": 42}),
                    issue=copy.deepcopy(self.issue), sender=self.actor,
                    comment=dict(user=self.actor, id=cid, body=body, created_at="2026-12-25T09:00:00Z",
                                 issue_url=self.issue["url"]))

    def send(self, body, cid=101, reviewers=()):
        event = self.event(body, cid)
        api = Mock(side_effect=[{"permission": "write"}, event["comment"]])
        return ir.handle(self.root, event, self.repo, reviewers, api)

    def records(self, path):
        store = FeedbackStore(self.root)
        if path == self.history:
            return store.read()
        return [json.loads(row) for row in open_bytes(path.read_bytes(), store.key).splitlines()]

    def test_display_order_batch_reason_and_replay(self):
        command = "approve #1 -- 判断清晰\n/reject #2"
        reply = self.send(command)
        self.assertIn("positive", reply)
        self.assertNotIn("判断清晰", reply)
        first, second = self.records(self.history)
        self.assertIn("## 1. [SHORTLISTED] " + first["title"], self.issue["body"])
        self.assertEqual(first["reason"], "判断清晰")
        self.assertEqual(second["label"], "negative")
        self.assertEqual(len(self.records(self.export)), 2)
        self.send(command)
        self.assertEqual(len(self.records(self.history)), 2)

    def test_rendered_order_drives_status_without_echoing_reasons(self):
        for weekly, renderer in ((False, validate_triage), (True, validate_digest)):
            with self.subTest(weekly=weekly):
                if weekly:
                    self.publish(True, freeze=False)
                channel = "digests" if weekly else "triage"
                folder = next((self.root / channel).iterdir())
                pitches = json.loads((folder / "01_pitches.json").read_bytes())
                order = [p["pitchId"] for p in pitches]
                (folder / "display_order.json").write_text(json.dumps(order))
                markdown = renderer.render_digest(folder)
                html = unescape(renderer.render_digest_html(folder))
                (folder / "digest.md").write_text(markdown, encoding="utf8")
                index = ir.report_index(folder, markdown)
                self.assertEqual([p["pitch_id"] for p in index["papers"]], order)
                positions = [html.index(p["title"]) for p in pitches]
                self.assertEqual(positions, sorted(positions))
                number = 15 if weekly else 11
                (self.root / f"feedback/issues/{number}.json").unlink(missing_ok=True)
                self.issue = self.publish(weekly)
                self.send("approve #1 -- PRIVATE_REASON", cid=number)
                status = self.send("status #1")
                self.assertIn("positive", status)
                self.assertNotIn("PRIVATE_REASON", status)
                self.assertEqual(self.records(self.history)[-1]["pitch_id"], order[0])

    def test_corrections_and_older_event_cannot_revert(self):
        self.send("/approve #1")
        self.send("reject #1", 103)
        self.send("approve #1", 102)
        self.assertEqual(self.records(self.export)[0]["label"], "negative")
        self.assertIn("negative", self.send("status #1"))
        self.send("defer #1", 104)
        self.assertEqual(self.records(self.export), [])
        self.send("clear #1", 105)
        self.assertEqual(len(self.records(self.history)), 5)
        self.assertIn("cleared", self.send("/status"))

    def test_same_paper_two_reports(self):
        self.send("approve #1")
        self.issue = self.publish(True)
        self.send("reject #1", 102)
        rows = self.records(self.export)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["channel"], "digests")
        self.assertEqual(rows[0]["model_decision"], "must_read")
        self.assertEqual(rows[0]["label"], "negative")

    def test_same_day_overwrite_keeps_snapshot(self):
        (self.root / "triage/2026-W52_20261225/01_pitches.json").write_text("[]")
        self.send("approve #1")
        self.assertEqual(len(self.records(self.history)), 1)

    def test_older_verified_report_and_mismatched_delivery(self):
        self.issue = self.publish(True, freeze=False)
        self.assertIn("unrated", self.send("/status"))
        self.issue["number"] = 33
        with self.assertRaises(ir.Refused):
            self.send("approve #1")
        self.assertFalse(self.history.exists())

    def test_refuse_modified_issue(self):
        self.issue["body"] = self.issue["body"].replace("## 1.", "## 3.")
        with self.assertRaises(ir.Refused):
            self.send("approve #1")
        self.assertFalse(self.history.exists())

    def test_invalid_batch_writes_nothing(self):
        for text in ("approve #1\nreject #999", "/approve #1\ndefer #1", "reject #0",
                     "approve #1\nexplain", "approve #1 extra", "approve #1 -- " + "x" * 501):
            with self.subTest(text=text), self.assertRaises(ir.Refused):
                self.send(text)
        self.assertFalse(self.history.exists())

    def test_read_only_and_ignored_comments(self):
        self.assertIn("approve", self.send("/help"))
        self.assertIn("unrated", self.send("status"))
        for text in ("", "I approve #1", "> /reject #1", "/spec #1", "`approve #1`"):
            self.assertEqual(self.send(text), "")
        self.assertFalse(self.history.exists())
        self.assertFalse(self.export.exists())

    def test_only_authorized_humans_on_report_issues(self):
        for key, value in [("pull_request", {}), ("user", {"login": "anyone"}), ("labels", [])]:
            event = self.event("approve #1")
            event["issue"][key] = value
            api = Mock()
            self.assertEqual(ir.handle(self.root, event, self.repo, (), api), "")
            api.assert_not_called()
        for action in ("edited", "deleted"):
            event = dict(self.event("approve #1"), action=action)
            self.assertEqual(ir.handle(self.root, event, self.repo, (), Mock()), "")
        self.actor["id"] = 99
        self.assertEqual(self.send("approve #1"), "")
        self.actor["type"] = "Bot"
        self.assertEqual(self.send("approve #1", reviewers=["99"]), "")
        self.assertFalse(self.history.exists())

    def test_separate_reviewers(self):
        self.send("approve #1")
        self.actor.update(id=99, login="colleague")
        self.send("reject #1", 102, ["99"])
        self.assertEqual(len(self.records(self.export)), 2)

    def test_permission_revoked_or_edited_comment(self):
        event = self.event("approve #1")
        api = Mock(return_value={"permission": "read"})
        self.assertEqual(ir.handle(self.root, event, self.repo, (), api), "")
        api = Mock(side_effect=[{"permission": "admin"}, dict(event["comment"], body="reject #1")])
        self.assertEqual(ir.handle(self.root, event, self.repo, (), api), "")
        self.assertFalse(self.history.exists())

    def test_workflow_has_no_prompt_or_model_access(self):
        workflow = (ROOT / ".github/workflows/issue_responder.yml").read_text(encoding="utf8")
        for token in ("PREFERENCE_PRIVATE_KEY", "API_KEY", "_PROMPT", "comment.body", "pull_request_target"):
            self.assertNotIn(token, workflow)
        self.assertIn("lab-weekly-literature-digest-data-write", workflow)
        self.assertIn("types: [created]", workflow)
        for name in ("run_digest_pipeline.py", "run_triage_pipeline.py", "run_vendor_triage.py"):
            code = (ROOT / "scripts" / name).read_text(encoding="utf8")
            self.assertNotIn("issue_responder", code)
            self.assertNotIn("feedback/", code)
