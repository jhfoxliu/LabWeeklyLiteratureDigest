"""Historical offline regression cases."""
import json
import logging
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "scripts"))
import fetch_candidates as f
import run_digest_pipeline as d
import security_gates as sg


class Review(unittest.TestCase):
    def setUp(self):
        self.p, self.c, self.r, self.v = d.build_mock_digest_data()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = Path(self.tmp.name)

    def harvest(self, fetch):
        with patch.object(f, "fetch_crossref", fetch), patch.object(f, "setup_logger", return_value=logging.getLogger("offline")):
            return f.main(["--apis", "crossref", "--output-dir", str(self.t),
                           "--seen-db", str(self.t/"seen"), "--output-format", "jsonl"])

    def test_all_sources_failed(self):
        def offline(*args, **kwargs):
            raise TimeoutError("simulated outage")
        self.assertNotEqual(self.harvest(offline), 0, "All sources failed but harvester reported success")

    def test_config_limits(self):
        cfg = json.loads((root/"config"/"harvester_config.json").read_text(encoding="utf8"))
        limits = {}
        def source(client, start, end, journals, limit, *args):
            limits["api"] = limit
            return []
        def score(*args, **kwargs):
            limits["top"] = kwargs["top_k"]
            return []
        with patch.object(f, "score_and_filter", score):
            self.harvest(source)
        self.assertEqual(limits, dict(api=cfg["apis"]["max_per_api"], top=cfg["filtering"]["top_k"]))

    def test_filter_before_cap(self):
        data = self.t/"data.jsonl"
        data.write_text("".join(json.dumps(dict(title=f"Paper {i}", doi=f"10.1234/{i}"))+"\n" for i in [1,2]), encoding="utf8")
        ledger = self.t/"reviewed.json"
        d.save_reviewed_db(ledger,{d.paper_key("10.1234/1","Paper 1"):{"reviewed":True}})
        class ReachedClient(Exception):
            pass
        with patch.object(d,"build_client",side_effect=ReachedClient), self.assertRaises(ReachedClient, msg="Second paper should reach processing"):
            d.main(["--candidates",str(data),"--output-dir",str(self.t/"out"),"--reviewed-db",str(ledger),"--max-candidates","1"])

    def test_missing_critique(self):
        self.p.append(dict(self.p[0],pitchId="extra"))
        self.assertTrue(sg.validate_triage_hop("critique",self.c,pitches=self.p)[0])

    def test_missing_rebuttal(self):
        self.c.append(dict(self.c[0],pitchId="extra"))
        self.assertTrue(sg.validate_triage_hop("rebuttal",self.r,critiques=self.c)[0])

    def test_extra_verdict(self):
        self.v.append(dict(self.v[0],pitchId="extra"))
        self.assertTrue(sg.validate_triage_hop("verdict",self.v,critiques=self.c,max_shortlist=5)[0])


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    unittest.main(verbosity=2)


def setUpModule():
    from prompt_fixtures import install_test_settings
    install_test_settings()
