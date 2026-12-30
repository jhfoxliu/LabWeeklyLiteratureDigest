"""Historical offline regression cases."""
import json, logging, os, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch, Mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import run_digest_pipeline as d
import security_gates as sg

class ReviewV2(unittest.TestCase):
    def setUp(self):
        self.p,self.c,self.r,self.v=d.build_mock_digest_data()
        self.orig=dict(candidateId="cand_001",title="Source title",doi="",url="https://pubmed.ncbi.nlm.nih.gov/123/",sources=["pubmed"])
        self.p[0]["candidateId"]="cand_001"

    def bind(self):
        return d.bind_and_backfill_pitches(self.p,[self.orig],logging.getLogger())

    def test_missing_doi_stays_missing(self):
        self.assertFalse(self.bind()[0]["sourceApiRef"].get("doi"))

    def test_duplicate_candidate(self):
        self.p[1]["candidateId"]="cand_001"
        self.assertLessEqual(len(self.bind()),1)

    def test_duplicate_answer(self):
        self.r[0]["answers"].append(dict(self.r[0]["answers"][0]))
        self.assertTrue(sg.validate_triage_hop("rebuttal",self.r,critiques=self.c)[0])

    def test_original_abstract_reaches_rebuttal(self):
        marker="Original abstract marker 314159"
        cand=dict(self.orig,abstract=marker+" in this peer reviewed study with multiple independent results.",doi=self.p[0]["sourceApiRef"]["doi"])
        client=Mock(provider="offline",model="offline")
        client.generate.side_effect=[json.dumps(batch[:1]) for batch in (self.p,self.c,self.r,self.v)]
        with tempfile.TemporaryDirectory() as t, patch.dict(os.environ,{"WATCHDOG_ENABLED":"0","WATCHDOG_REQUIRED":"0","STRICT_SECRET_PROMPTS":"0"}), patch.object(d,"build_client",return_value=client),patch("urllib.request.urlopen",side_effect=AssertionError("offline")):
            src=Path(t)/"in.jsonl"
            src.write_text(json.dumps(cand),encoding="utf8")
            self.assertEqual(d.main(["--candidates",str(src),"--output-dir",t,"--no-fetch-methods","--google-search","off"]),0)
            prompts=[c.args[1] for c in client.generate.call_args_list]
            self.assertEqual(len(prompts),4)
            self.assertIn(marker,prompts[0])
            self.assertTrue(marker in prompts[2],"Original abstract omitted from evidence check")
if __name__=="__main__":
    logging.disable(logging.CRITICAL)
    unittest.main(verbosity=2)


def setUpModule():
    from prompt_fixtures import install_test_settings
    install_test_settings()
