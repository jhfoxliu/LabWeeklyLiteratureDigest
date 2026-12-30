"""Historical offline regression cases."""
import json,sys,unittest,tempfile,logging
from pathlib import Path
from dataclasses import asdict
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import fetch_candidates as f
import run_digest_pipeline as d

def paper(title,doi="",pmid=None,src="pubmed"):
    return f.CandidatePaper(doi,title,"Journal","2026-01-01","Example abstract",
                            "https://example.org/article",sources=[src],pmid=pmid)

class Identity(unittest.TestCase):
    def test_non_ascii_titles(self):
        pair=[paper(t) for t in ("城市空气质量研究","海洋生态变化研究")]
        self.assertEqual(len(f.merge_and_dedupe(pair)),2)

    def test_greek_letters(self):
        self.assertNotEqual(d.paper_key("", "A survey of α"),d.paper_key("", "A survey of β"))

    def test_identifier_formats(self):
        for doi in ["doi:10.1234/A","https://dx.doi.org/10.1234/A","https://doi.org/10.1234/A"]:
            with self.subTest(doi=doi):
                self.assertEqual((paper("Study",doi).dedupe_key(),d.paper_key(doi,"Study")),("doi:10.1234/a",)*2)

    def test_pmid_in_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            src=Path(tmp)/"latest.jsonl"
            src.write_text(json.dumps(asdict(paper("Study",pmid="123"))),encoding="utf8")
            rows=d.load_candidates_compact(src)
            bound=d.bind_and_backfill_pitches([{"candidateId":"cand_001","pitchId":"p1"}],rows,logging.getLogger())
            self.assertEqual(bound[0]["sourceApiRef"].get("pmid"),"123")

    def test_one_missing_doi(self):
        for order in [0,1]:
            pair=[paper("Study",pmid="123"),paper("Study","10.1234/a","123","europepmc")]
            items=f.merge_and_dedupe(pair[::-1] if order else pair)
            self.assertEqual(len(items),1)
            self.assertEqual(items[0].doi,"10.1234/a")
            self.assertEqual(set(items[0].sources),{"europepmc","pubmed"})

    def test_distinct_doi_not_merged_by_pmid(self):
        self.assertEqual(len(f.merge_and_dedupe([paper("Study","10.1234/a","123"),paper("Study","10.1234/b","123")])),2)

    def test_existing_ascii_key(self):
        self.assertEqual(paper("Article: test!").dedupe_key(),d.paper_key("","Article test"))

if __name__=="__main__":
    unittest.main(verbosity=2)

