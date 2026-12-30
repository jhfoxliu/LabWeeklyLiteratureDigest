import os
import unittest
from unittest.mock import patch
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import run_triage_pipeline as pipeline
import lab_weekly_literature_digest_security_gates as gates


class ModelDefaults(unittest.TestCase):
    def test_gemini(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY":"mock"}, clear=True):
            self.assertEqual(pipeline.build_client("searcher",None,None).model,"gemini-helium")
            self.assertEqual(pipeline.build_client("auditor",None,None).model,"gemini-4-neon")
            self.assertEqual(gates.WatchdogClient().model,"gemini-helium")

    def test_sol(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY":"mock"}, clear=True):
            self.assertEqual(gates.WatchdogClient().model,"gpt-6.2-sol")
            for role in ("searcher","auditor"):
                client=pipeline.build_client(role,None,None)
                self.assertEqual(client.model,"gpt-6.2-sol")
                with patch.object(client,"_post_json",return_value={"choices":[{"message":{"content":"ok"}}]}) as post:
                    client._call_openai("system","prompt",None)
                    payload=post.call_args.args[2]
                    self.assertIn("max_completion_tokens",payload)
                    self.assertNotIn("max_tokens",payload)
                    self.assertNotIn("temperature",payload)

    def test_override(self):
        env={"OPENAI_API_KEY":"mock","LLM_MODEL":"custom","AUDITOR_MODEL":"override"}
        with patch.dict(os.environ,env,clear=True):
            self.assertEqual(pipeline.build_client("searcher",None,None).model,"custom")
            self.assertEqual(pipeline.build_client("auditor",None,None).model,"override")
            self.assertEqual(pipeline.build_client("auditor",None,"manual").model,"manual")
