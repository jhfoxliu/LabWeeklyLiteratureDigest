import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from prompt_fixtures import SETTINGS
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import run_digest_pipeline as pipeline


class PrivatePrompts(unittest.TestCase):
    def test_every_missing_secret_blocks_before_client(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(pipeline, "build_client") as client:
            src = Path(tmp) / "input.jsonl"
            src.write_text(json.dumps({"title":"Fixture paper", "doi":"10.1000/test"}))
            for name in SETTINGS:
                env = dict(SETTINGS, STRICT_SECRET_PROMPTS="0")
                env[name] = "  "
                with self.subTest(name=name), patch.dict(os.environ, env, clear=True):
                    with self.assertRaisesRegex(RuntimeError, "GitHub Actions" if name == "GITHUB_ACTIONS" else name):
                        pipeline.main(["--candidates", str(src), "--output-dir", tmp])
            client.assert_not_called()

    def test_invalid_stages_report_only_names(self):
        for bad in ["sensitive-invalid", "[]", "{}", '{"pitch":"sensitive-invalid"}']:
            with patch.dict(os.environ, dict(SETTINGS, DIGEST_STAGE_PROMPTS=bad), clear=True):
                with self.assertRaisesRegex(RuntimeError, "DIGEST_STAGE_PROMPTS") as error:
                    pipeline.load_private_prompts()
                self.assertNotIn("sensitive-invalid", str(error.exception))

    def test_each_stage_receives_only_its_instructions(self):
        with patch.dict(os.environ, SETTINGS, clear=True):
            searcher, auditor, stages = pipeline.load_private_prompts()
            self.assertNotEqual(searcher, auditor)
            for key in stages:
                result = pipeline.stage_input(key, stages, "<data/>")
                self.assertNotIn("fixture-focus", result)
                for other in stages:
                    self.assertEqual(stages[other] in result, other == key)

    def test_literal_echo_is_blocked_without_exposing_value(self):
        marker = "private fixture only for this test"
        with patch.dict(os.environ, dict(SETTINGS, SEARCHER_SYSTEM_PROMPT=marker), clear=True):
            with self.assertRaises(RuntimeError) as error:
                pipeline.check_private_output(marker, "pitch")
            self.assertNotIn(marker, str(error.exception))
