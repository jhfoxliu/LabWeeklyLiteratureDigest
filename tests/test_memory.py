"""Exercise the vault and the review boundary without network access or real secrets."""
from contextlib import chdir
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from pyrage import passphrase, x25519

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import github_secrets
import memory_adjustment as memory
import review_inputs
import setup_vault
from private_store import FeedbackStore, VaultError, active, json_bytes, jsonl, open_bytes, seal


def event(n, action="approve", journal="Example", paper=None):
    return dict(comment_id=n, created_at="2026-01-01", reviewer_id=42, paper_key=paper or str(n),
                action=action, journal=journal, reason="PRIVATE_REASON")


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fb, self.prefs = x25519.Identity.generate(), x25519.Identity.generate()
        self.enterContext(patch.dict(os.environ, {"FEEDBACK_PRIVATE_KEY": str(self.fb)}))

    def test_migrate_verify_and_refuse_plaintext(self):
        old = self.root / "feedback"
        old.mkdir()
        events = [event(1), event(2, "clear", paper="1"), event(3, "reject")]
        history = old / "events.jsonl"
        export = old / "current.jsonl"
        history.write_bytes(jsonl(events))
        export.write_bytes(jsonl(events))
        with self.assertRaises(VaultError):
            FeedbackStore(self.root)
        with self.assertRaises(VaultError):
            FeedbackStore(self.root, migrating=True).migrate()
        self.assertTrue(history.exists())
        export.write_bytes(jsonl(active(events)))
        FeedbackStore(self.root, migrating=True).migrate()
        self.assertFalse(history.exists() or export.exists())
        vault = FeedbackStore(self.root)
        self.assertEqual(vault.read(), events)
        self.assertEqual(open_bytes(vault.export.read_bytes(), self.fb), jsonl([events[-1]]))
        for path in old.rglob("*.age"):
            self.assertNotIn(b"PRIVATE_REASON", path.read_bytes())
        with patch.dict(os.environ, {"FEEDBACK_PRIVATE_KEY": str(self.prefs)}):
            with self.assertRaises(VaultError):
                FeedbackStore(self.root).read()
        vault.export.write_bytes(vault.export.read_bytes()[:-1])
        with self.assertRaises(VaultError):
            vault.read()

    def test_aggregate_current_votes_only(self):
        events = [event(1), event(2), event(3), event(4, "reject", paper="1"),
                  event(5, journal="Rare"), event(6), event(7, "defer", paper="6")]
        FeedbackStore(self.root).append([], events)
        with self.assertRaises(ValueError):
            memory.aggregate(self.root, str(self.fb.to_public()))
        envelope = memory.aggregate(self.root, str(self.prefs.to_public()))
        with self.assertRaises(VaultError):
            open_bytes(envelope, self.fb)
        self.assertEqual(json.loads(open_bytes(envelope, self.prefs)), {"example": 1/7})

    def phase(self, phase, channel="triage"):
        with patch.object(sys, "argv", ["memory_adjustment.py", phase, channel]):
            memory.main()

    def test_switch_defaults_off_and_rejects_mixed_credentials(self):
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "PROMPT": "fixture"}, clear=True):
            with self.assertRaisesRegex(ValueError, "disabled"):
                self.phase("aggregate")
            for key in ("FEEDBACK_PRIVATE_KEY", "PREFERENCE_PRIVATE_KEY"):
                with patch.dict(os.environ, {key: "test"}):
                    with self.assertRaisesRegex(RuntimeError, "vault"):
                        github_secrets.secret("PROMPT")

    def test_encrypted_selection_and_ranking_for_both_reviews(self):
        code = self.root / "repo-code"
        (code / "config").mkdir(parents=True)
        self.enterContext(patch.object(memory, "__file__", str(code / "scripts/memory_adjustment.py")))
        self.enterContext(chdir(self.root))
        os.environ.update(MEMORY_ADJUSTMENT_ENABLED="true", PREFERENCE_PUBLIC_KEY=str(self.prefs.to_public()))
        root = Path("repo-data")
        FeedbackStore(root).append([], [event(1), event(2), event(3)])
        self.phase("aggregate")
        Path("sealed").mkdir()
        Path("signal.age").rename("sealed/signal.age")
        del os.environ["FEEDBACK_PRIVATE_KEY"]
        os.environ["PREFERENCE_PRIVATE_KEY"] = str(self.prefs)
        cfg = {"pool_size": 1, "topics": {"other": -0.1}, "exploration_ratio": 0}
        (code / "config/preferences.json.age").write_bytes(seal(json_bytes(cfg), self.prefs.to_public()))
        rows = [dict(title="Other", journal="Another"), dict(title="Preferred", journal="Example")]
        source = root / "candidates/latest.jsonl"
        source.parent.mkdir()
        source.write_bytes(jsonl(rows))
        report = Path("incoming")
        report.mkdir()
        pitches = [dict(pitchId=str(i), title=r["title"], sourceApiRef=r) for i, r in enumerate(rows)]
        verdicts = [dict(pitchId=str(i), finalScore=3) for i in range(2)]
        (report / "01_pitches.json").write_bytes(json_bytes(pitches))
        (report / "04_verdict.json").write_bytes(json_bytes(verdicts))
        for channel in ("triage", "digest"):
            self.phase("select", channel)
            file = Path("select.json")
            manifest = json.loads(file.read_bytes())
            self.assertEqual(set(manifest), {"source", "ids"})
            self.assertEqual(manifest["ids"], [review_inputs.fingerprint(rows[1])])
            self.assertEqual(review_inputs.selected(rows, file, source), [rows[1]])
            self.phase("rank", channel)
            order = Path("rank.json").read_bytes()
            self.assertEqual(json.loads(order), ["1", "0"])
            (report / "display_order.json").write_bytes(order)
            self.assertEqual(review_inputs.report_order(report, verdicts), verdicts[::-1])
            self.assertEqual(json.loads((report / "04_verdict.json").read_bytes()), verdicts)
        source.write_bytes(b"")
        with self.assertRaises(ValueError):
            review_inputs.selected(rows, file, source)
        (report / "display_order.json").write_bytes(b'["0","0"]')
        with self.assertRaises(ValueError):
            review_inputs.report_order(report, verdicts)

    def test_weighted_order_respects_decision_groups(self):
        pitches = [dict(pitchId=i, title=i, sourceApiRef={}) for i in "abc"]
        verdicts = [
            dict(pitchId=i, decision=group, finalScore=score,
                 rubric=dict(rigor=rigor, novelty=2, labRelevance=2, actionability=2))
            for i, group, score, rigor in (("a", "recommended", 3, 4),
                                           ("b", "recommended", 4, 2), ("c", "skim", 5, 5))
        ]
        (self.root / "01_pitches.json").write_bytes(json_bytes(pitches))
        (self.root / "04_verdict.json").write_bytes(json_bytes(verdicts))
        self.assertEqual(memory.rank(self.root, "digest", {}, {}), ["b", "a", "c"])
        cfg = memory.policy({"digest": dict(rigor=1, novelty=0, labRelevance=0, actionability=0)})
        self.assertEqual(memory.rank(self.root, "digest", cfg, {}), ["a", "b", "c"])

    def test_policy_rejects_unknown_fields_and_bad_weights(self):
        for profile in ({"prompt": "x"}, {"pool_size": True}, {"topics": {"x": float("nan")}},
                        {"history_weight": 2}, {"digest": {"rigor": 1}}):
            with self.assertRaises(ValueError):
                memory.policy(profile)

    def test_model_workspace_allowlist(self):
        del os.environ["FEEDBACK_PRIVATE_KEY"]
        # This test uses only local repositories. Isolate the fixture from inherited Git settings.
        os.environ.update(GIT_CONFIG_COUNT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        origin = self.root / "origin"
        origin.mkdir()
        def git(*args):
            subprocess.run(["git", *args], cwd=origin, check=True, stdout=subprocess.DEVNULL)
        git("init", "-b", "data/harvester")
        for name in ("feedback/events.jsonl", "feedback/encrypted/1.json.age", "candidates/latest.jsonl",
                     "digests/test/digest.md", "digests/test/display_order.json"):
            path = origin / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(b"sample")
        git("add", ".")
        git("-c", "user.email=test@example.org", "-c", "user.name=test", "commit", "-m", "test")
        dest = self.root / "workspace"
        review_inputs.checkout("digest", dest, str(origin))
        self.assertFalse((dest / "feedback").exists() or (dest / ".git").exists())
        self.assertEqual((dest / "candidates/latest.jsonl").read_bytes(), b"sample")
        self.assertEqual((dest / "digests/test/digest.md").read_bytes(), b"")
        self.assertFalse((dest / "digests/test/display_order.json").exists())

    def test_setup_routes_secrets_to_distinct_environments(self):
        backup = self.root / "private/keys.age"
        password = "ephemeral test phrase"
        with patch.object(setup_vault, "gh", return_value=b"[]") as gh, \
             patch.object(setup_vault, "getpass", return_value=password):
            setup_vault.initialize("test/example", backup)
        keys = json.loads(passphrase.decrypt(backup.read_bytes(), password))
        self.assertNotEqual(keys["FEEDBACK_PRIVATE_KEY"], keys["PREFERENCE_PRIVATE_KEY"])
        writes = [c for c in gh.call_args_list if c.args[1] == "set"]
        self.assertEqual(len(writes), 3)
        for call in writes:
            name = call.args[2]
            self.assertIn(name, setup_vault.ENVIRONMENTS[call.args[-1]])
            self.assertTrue(call.kwargs["data"] == keys[name].encode("ascii"))
            self.assertNotIn(keys[name], call.args)
        config = self.root / "code/config"
        config.mkdir(parents=True)
        profile = self.root / "private/profile.json"
        profile.write_bytes(b'{"pool_size": 2}')
        with patch.object(setup_vault, "REPO", config.parent):
            setup_vault.encrypt_profile(profile, backup.with_suffix(".pub"))
        key = x25519.Identity.from_str(keys["PREFERENCE_PRIVATE_KEY"])
        self.assertEqual(json.loads(open_bytes((config / "preferences.json.age").read_bytes(), key)), {"pool_size": 2})

    def test_workflow_boundaries(self):
        for channel in ("triage", "digest"):
            workflow = (ROOT / f".github/workflows/literature_{channel}.yml").read_text(encoding="utf8")
            signal, rest = workflow.split("  memory-select:\n")
            selector, rest = rest.split(f"  {channel}-compute:\n")
            review, rest = rest.split("  memory-rank:\n")
            rank = rest.split("  publish-")[0]
            self.assertIn("vars.MEMORY_ADJUSTMENT_ENABLED == 'true'", signal)
            self.assertIn("environment: feedback-vault", signal)
            self.assertNotIn("PREFERENCE_PRIVATE_KEY", signal)
            for part in (selector, rank):
                self.assertIn("environment: preference-vault", part)
                self.assertNotIn("FEEDBACK_PRIVATE_KEY", part)
                self.assertNotIn("SYSTEM_PROMPT", part)
            for term in ("PRIVATE_KEY", "environment:", "signal.age", "feedback/", "DIGEST_LAB_FOCUS"):
                self.assertNotIn(term, review)
            self.assertIn("selection/select.json", review)
