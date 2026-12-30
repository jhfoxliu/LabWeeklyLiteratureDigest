"""Cross-batch paper identity regression tests."""
import json,logging,sys,tempfile,unittest
from pathlib import Path
from dataclasses import asdict
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import fetch_candidates as f
import run_digest_pipeline as d

def paper(pmid,doi="",title="Example study"):
    return f.CandidatePaper(doi,title,"Journal","2026-01-01","Sample abstract",
                            "https://example.org/article",sources=["pubmed"],pmid=pmid)

class CrossBatch(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.queue=self.root/"pending.json"
        self.db=self.root/"ledger.json"

    def enqueue(self,*papers):
        src=self.root/"latest.jsonl"
        src.write_text("".join(json.dumps(asdict(p))+"\n" for p in papers),encoding="utf8")
        self.assertEqual(d.main(["--enqueue-only","--candidates",str(src),"--pending-queue",str(self.queue),"--reviewed-db",str(self.db),"--output-dir",str(self.root/"out")]),0)
        return list(d.load_pending_queue(self.queue).values())

    def test_distinct_pmids_same_title(self):
        rows=[paper("101"),paper("102")]
        self.assertEqual(len(f.merge_and_dedupe(rows)),2)

    def test_same_pmid_changed_title(self):
        rows=[paper("101"),paper("101",title="Revised study")]
        self.assertEqual(len(f.merge_and_dedupe(rows)),1)

    def test_queue_preserves_distinct_records(self):
        self.assertEqual(len(self.enqueue(paper("101"),paper("102"))),2)

    def test_late_doi_enriches_pending(self):
        self.enqueue(paper("101"))
        records=self.enqueue(paper("101","10.1234/x"))
        self.assertEqual(len(records),1)
        self.assertEqual(records[0]["doi"],"10.1234/x")

    def test_doi_disappears_next_week(self):
        self.enqueue(paper("101","10.1234/x"))
        records=self.enqueue(paper("101"))
        self.assertEqual(len(records),1)
        self.assertEqual(records[0]["doi"],"10.1234/x")

    def test_completed_review_then_late_doi(self):
        import os
        from unittest.mock import Mock,patch
        src=self.root/"latest.jsonl"
        src.write_text(json.dumps(asdict(paper("101")))+"\n",encoding="utf8")
        client=Mock(provider="offline",model="mock")
        pitches,c,r,v=d.build_mock_digest_data()
        pitches[0]["candidateId"]="cand_001"
        client.generate.side_effect=[json.dumps(group[:1]) for group in (pitches,c,r,v)]
        with patch.dict(os.environ,{"WATCHDOG_ENABLED":"0","WATCHDOG_REQUIRED":"0","STRICT_SECRET_PROMPTS":"0"}), patch.object(d,"build_client",return_value=client), patch("urllib.request.urlopen",side_effect=AssertionError("offline")):
            rc=d.main(["--candidates",str(src),"--pending-queue",str(self.queue),"--reviewed-db",str(self.db),"--output-dir",str(self.root/"out"),"--google-search","off","--no-fetch-methods"])
        self.assertEqual(rc,0)
        self.assertEqual(self.enqueue(paper("101","10.1234/x")),[])
        self.assertEqual(next(iter(d.load_reviewed_db(self.db).values()))["pmid"],"101")

    def test_reviewed_pmid_not_requeued(self):
        d.save_reviewed_db(self.db,{"doi:10.1234/x":dict(doi="10.1234/x",pmid="101",reviewed=True)})
        self.assertEqual(len(self.enqueue(paper("101"))),0)

    def test_conflicting_dois_remain_separate(self):
        self.enqueue(paper("101","10.1234/x"))
        self.assertEqual(len(self.enqueue(paper("101","10.1234/y"))),2)

    def test_no_identifier_preserves_title_fallback(self):
        self.assertEqual(len(self.enqueue(paper(None),paper(None))),1)

if __name__=="__main__":
    logging.disable(logging.CRITICAL)
    unittest.main(verbosity=2)


def setUpModule():
    from prompt_fixtures import install_test_settings
    install_test_settings()
