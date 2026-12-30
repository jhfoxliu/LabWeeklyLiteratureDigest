"""Historical offline regression cases."""
import json,sys,unittest,tempfile,logging
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import run_digest_pipeline as d

def paper(title,doi="",pmid=None,src="pubmed"):
    return {"doi": doi, "title": title, "journal": "Journal", "pub_date": "2026-01-01",
            "abstract": "Example abstract", "url": "https://example.org/article",
            "sources": [src], "pmid": pmid}

class Identity(unittest.TestCase):
    def test_greek_letters(self):
        self.assertNotEqual(d.paper_key("", "A survey of α"),d.paper_key("", "A survey of β"))

    def test_identifier_formats(self):
        for doi in ["doi:10.1234/A","https://dx.doi.org/10.1234/A","https://doi.org/10.1234/A"]:
            with self.subTest(doi=doi):
                self.assertEqual(d.paper_key(doi,"Study"),"doi:10.1234/a")

    def test_pmid_in_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            src=Path(tmp)/"latest.jsonl"
            src.write_text(json.dumps(paper("Study",pmid="123")),encoding="utf8")
            rows=d.load_candidates_compact(src)
            bound=d.bind_and_backfill_pitches([{"candidateId":"cand_001","pitchId":"p1"}],rows,logging.getLogger())
            self.assertEqual(bound[0]["sourceApiRef"].get("pmid"),"123")

    def test_existing_ascii_key(self):
        self.assertEqual(d.paper_key("","Article: test!"),d.paper_key("","Article test"))

if __name__=="__main__":
    unittest.main(verbosity=2)

