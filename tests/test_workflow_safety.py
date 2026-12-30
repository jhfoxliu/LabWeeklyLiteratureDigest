"""Offline regressions for failures at the workflow boundaries."""
import copy
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from prompt_fixtures import SETTINGS

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import fetch_candidates as harvest
import fetch_methods
import harvest_vendors
import housekeeper
import run_deep_audit as deep
import run_digest_pipeline as digest
import run_triage_pipeline as triage
import run_vendor_triage as vendor


class Safety(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.enterContext(patch.dict(os.environ, SETTINGS, clear=True))
        self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError("offline")))

    def test_all_sources_failed_preserves_batch_and_hides_credentials(self):
        latest = self.root / "latest.jsonl"
        latest.write_text("previous")
        key = "offline-test-only-key"
        log = self.root / "run.log"
        with patch.object(harvest.HttpClient, "get_bytes", side_effect=TimeoutError(key)):
            rc = harvest.main(["--apis", "all", "--output-dir", str(self.root), "--update-latest",
                               "--log-file", str(log), "--log-level", "DEBUG", "--ncbi-api-key", key])
        harvest.setup_logger(None, "INFO")
        self.assertNotEqual(rc, 0)
        self.assertEqual(latest.read_text(), "previous")
        self.assertNotIn(key, log.read_text())
        self.assertFalse(list(self.root.glob("run_summary*")))

    def test_partial_success_and_legitimate_empty_batch(self):
        with patch.object(harvest, "fetch_crossref", side_effect=TimeoutError("private")), \
             patch.object(harvest, "fetch_pubmed", return_value=[]):
            rc = harvest.main(["--apis", "crossref,pubmed", "--output-dir", str(self.root),
                               "--output-format", "md", "--log-file", "", "--seen-db", str(self.root / "seen"),
                               "--update-latest"])
        self.assertEqual(rc, 0)
        self.assertEqual((self.root / "latest.jsonl").read_bytes(), b"")
        summary = (self.root / "latest_summary.json").read_text()
        self.assertNotIn("private", summary)
        self.assertEqual(json.loads(summary)["api_stats"]["crossref"]["status"], "error")

    def test_ambiguous_and_unmatched_nominations(self):
        pitch = triage.build_mock_triage_data()[0][0]
        candidate = dict(title=pitch["title"], doi=pitch["sourceApiRef"]["doi"])
        for pool in ([], [candidate, candidate], [dict(candidate, title="Other paper")]):
            with self.assertRaises(ValueError):
                triage.bind_pitches([copy.deepcopy(pitch)], pool)
        with self.assertRaises(ValueError):
            triage.bind_pitches([copy.deepcopy(pitch), copy.deepcopy(pitch)], [candidate])

    def test_real_path_and_publication_rebuild(self):
        docs = triage.build_mock_triage_data()
        pool = self.root / "pool.jsonl"
        records = [dict(title=p["title"], doi=p["sourceApiRef"]["doi"],
                        url=p["sourceApiRef"]["url"], abstract="Offline sample abstract.")
                   for p in docs[0]]
        pool.write_text("".join(json.dumps(c) + "\n" for c in records))
        docs[0][0]["sourceApiRef"]["url"] = "https://example.org/wrong"
        client = Mock(provider="offline", model="offline")
        client.generate.side_effect = [json.dumps(d) for d in docs]
        stage = self.root / "stage"
        with patch.object(triage, "build_client", return_value=client):
            self.assertEqual(triage.main(["--candidates", str(pool), "--output-dir", str(stage),
                                         "--no-fetch-methods", "--google-search", "off"]), 0)
        self.assertEqual(client.generate.call_count, 4)
        self.assertNotIn("example.org/wrong", (stage / "01_pitches.json").read_text())
        (stage / "digest.md").write_text("untrusted report")
        dest = self.root / "publish"
        triage.publish_report(stage, dest, pool, 2, 2)
        self.assertNotIn("untrusted report", (dest / "digest.md").read_text(encoding="utf8"))
        self.assertTrue((dest / "digest.html").is_file())
        with self.assertRaises(ValueError):
            triage.publish_report(stage, dest, pool, 1, 2)
        (stage / "03_rebuttals.json").write_text("[]")
        with self.assertRaises(ValueError):
            triage.publish_report(stage, dest, pool, 2, 2)

    @patch.dict(os.environ, {"DIGEST_LAB_FOCUS": "PRIVATE_SENTINEL"})
    def test_review_context_is_scoped_to_one_run(self):
        for pipeline, fixture in ((triage, triage.build_mock_triage_data),
                                  (digest, digest.build_mock_digest_data)):
            for batch in ("FirstBatch", "SecondBatch"):
                with self.subTest(pipeline=pipeline.__name__, batch=batch):
                    docs = [stage[:1] for stage in fixture()]
                    pitch = docs[0][0]
                    if pipeline is digest:
                        pitch["candidateId"] = "cand_001"
                    pool = [
                        dict(title=pitch["title"], doi=pitch["sourceApiRef"]["doi"],
                             url=pitch["sourceApiRef"]["url"], abstract=batch + " selected text."),
                        dict(title="Comparison paper", doi="10.1000/comparison",
                             matched_keywords=["PRIVATE_SENTINEL"], hidden="PRIVATE_SENTINEL",
                             abstract=batch + " comparison text."),
                    ]
                    path = self.root / "input.jsonl"
                    path.write_text("".join(json.dumps(c) + "\n" for c in pool), encoding="utf8")
                    client = Mock(provider="offline", model="offline")
                    client.generate.side_effect = [json.dumps(doc) for doc in docs]
                    with patch.object(pipeline, "build_client", return_value=client):
                        pipeline.main(["--candidates", str(path), "--output-dir", str(self.root / "out"),
                                       "--max-pitches", "1", "--no-fetch-methods", "--google-search", "off"])
                    prompts = [c.args[1] for c in client.generate.call_args_list]
                    self.assertEqual(len(prompts), 4)
                    for index, prompt in enumerate(prompts):
                        self.assertNotIn("PRIVATE_SENTINEL", prompt)
                        self.assertEqual(batch + " comparison text." in prompt, index in (0, 2))
                        if batch == "SecondBatch":
                            self.assertNotIn("FirstBatch", prompt)
                    self.assertIn(batch + " selected text.", prompts[3])
                    self.assertIn("sanitized_primary", prompts[3])
                    self.assertIn('"max_pitches": 1', prompts[2])

    def test_unrelated_nomination_stops_before_auditor(self):
        pool = self.root / "input.jsonl"
        pool.write_text(json.dumps({"title": "Other paper", "doi": "10.1000/other"}))
        client = Mock(provider="offline", model="offline")
        client.generate.return_value = json.dumps(triage.build_mock_triage_data()[0])
        with patch.object(triage, "build_client", return_value=client), self.assertRaises(RuntimeError):
            triage.main(["--candidates", str(pool), "--output-dir", str(self.root), "--max-retries", "0"])
        client.generate.assert_called_once()
        self.assertFalse((self.root / "01_pitches.json").exists())

    def test_no_local_or_missing_canary(self):
        for field in ("GITHUB_ACTIONS", "LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN"):
            with patch.dict(os.environ, {field: ""}), patch.object(deep, "build_paper_source") as inbox:
                with self.assertRaises(RuntimeError):
                    deep.main(["--output-dir", str(self.root)])
                inbox.assert_not_called()

    def test_deep_roles_and_envelopes(self):
        (self.root / "sample.txt").write_text("Offline sample. " * 100)
        with patch.object(triage, "build_client"), patch.object(
            deep, "run_validated_object", side_effect=[{"title": "sample"}, {"buildDecision": "deferred"}]
        ) as review:
            deep.main(["--inbox", str(self.root), "--output-dir", str(self.root)])
        self.assertEqual(review.call_count, 2)
        for call, role in zip(review.call_args_list, ("SEARCHER", "AUDITOR")):
            self.assertIn(SETTINGS[role + "_SYSTEM_PROMPT"], call.args[2])
            self.assertIn(SETTINGS["LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN"], call.args[2])
            self.assertIn("<EXT_", call.args[3])

    def test_credential_echo_stops_before_retry(self):
        client = Mock(provider="offline", model="offline")
        client.generate.return_value = SETTINGS["LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN"]
        with self.assertRaisesRegex(RuntimeError, "blocked"):
            triage.run_validated_stage("pitch", client, "", "", lambda _: [], 2, logging.getLogger())
        client.generate.assert_called_once()

    def test_xml_origin_and_limit(self):
        url = "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC123/fullTextXML"
        with patch("urllib.request.build_opener") as opener:
            for other in ("https://example.org/", url + "?other", url.replace("https:", "http:")):
                with self.assertRaises(ValueError):
                    fetch_methods.fetch_xml(other)
            opener.assert_not_called()
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b"12345"
            with patch.object(fetch_methods, "MAX_XML_BYTES", 4), self.assertRaises(ValueError):
                fetch_methods.fetch_xml(url)
            response.read.assert_called_once_with(5)

    def test_archive_retention_uses_filename(self):
        old = self.root / "candidates_20000101_20000107.jsonl"
        old.touch()
        custom = self.root / "custom.json"
        custom.touch()
        os.utime(custom, (1, 1))
        queue = self.root / "vendor_new.jsonl"
        queue.touch()
        os.utime(queue, (1, 1))
        housekeeper.prune_old_files(self.root, 60, False, logging.getLogger())
        self.assertFalse(old.exists())
        self.assertTrue(queue.exists())
        self.assertTrue(custom.exists())

    def test_vendor_limit_preserves_unreviewed_items(self):
        items = [dict(item_id=f"vendor:test:{i}", title=f"Item {i}", vendor="Test",
                      summary="Offline", url=f"https://example.org/{i}") for i in range(51)]
        src = self.root / "items"
        src.write_text("".join(json.dumps(item) + "\n" for item in items))
        with patch.dict(os.environ, {"GEMINI_API_KEY": "dummy", "VENDOR_TRIAGE_PROMPTS": "fixture"}), \
             patch.object(vendor, "_call_llm_json", side_effect=vendor._mock_triage(items[:1], 1)):
            vendor.main(["--candidates", str(src), "--registry-dir", str(self.root / "db"),
                         "--output-dir", str(self.root), "--skip-registry-write"])
        reviewed = json.loads((self.root / "reviewed_ids.json").read_text())
        self.assertEqual(set(reviewed), {i["item_id"] for i in items[:50]})

    def test_vendor_backlog_survives_feed_rotation(self):
        cfg = self.root / "config.json"
        cfg.write_text("{}")
        item = {"item_id": "vendor:test:1", "title": "Pending", "url": ""}
        pending = self.root / "pending"
        pending.write_text(json.dumps(item))
        out = self.root / "new"
        harvest_vendors.harvest_vendors(cfg, self.root / "registry", self.root / "all", out, backlog=pending)
        self.assertEqual(json.loads(out.read_text()), item)

    def test_private_inputs_only_from_actions_secrets(self):
        for path in (ROOT / ".github" / "workflows").glob("*.yml"):
            for line in path.read_text(encoding="utf8").splitlines():
                key, _, value = line.strip().partition(":")
                if key.endswith(("_PROMPT", "_PROMPTS", "_DIRECTIVE_SECRET", "CANARY_TOKEN", "LAB_FOCUS")):
                    self.assertIn("secrets.", value, (path.name, key))
                    self.assertNotIn("vars.", value)
                    self.assertNotIn("inputs.", value)
        for name in ("security_gates.py", "lab_weekly_literature_digest_security_gates.py",
                     "run_vendor_triage.py", "run_digest_pipeline.py"):
            source = (ROOT / "scripts" / name).read_text(encoding="utf8")
            for forbidden in ("load_secret_or_file", "--prompts-file", "--lab-focus"):
                self.assertNotIn(forbidden, source)

    def test_publish_conditions(self):
        workflows = ROOT / ".github" / "workflows"
        for name in ("literature_triage", "literature_digest", "vendor_watch"):
            text = (workflows / (name + ".yml")).read_text(encoding="utf8")
            self.assertIn("inputs.dry_run != true && inputs.mock_agents != true", text)
            self.assertIn("queue: max", text)
            if name == "vendor_watch":
                self.assertIn("inputs.mock_vendors != true", text)
            else:
                self.assertIn("published_run.txt", text)
                self.assertIn("workflow_run.run_attempt", text)
