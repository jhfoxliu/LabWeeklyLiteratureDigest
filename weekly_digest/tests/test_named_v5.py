"""Historical offline regression cases."""
import json, logging, os, ssl, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch, Mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import send_email as mail
import run_digest_pipeline as d

class NamedV5(unittest.TestCase):
    def smtp(self, close_error=None, send_error=None):
        recipients=["a@example.org","b@example.org"]
        with patch.object(mail.smtplib,"SMTP_SSL") as smtp, patch.object(mail.smtplib,"SMTP",side_effect=AssertionError("offline")):
            smtp.return_value.__enter__.return_value=smtp.return_value
            smtp.return_value.__exit__.side_effect=close_error
            server=smtp.return_value
            server.send_message.return_value={}
            server.send_message.side_effect=send_error
            _,result=mail.send_via_smtp(mail.EmailMessage(),recipients,"smtp.invalid",465,"test","offline")
            server.send_message.assert_called_once()
            return result

    def test_disconnect_after_acceptance(self):
        result=self.smtp(close_error=TimeoutError("QUIT timeout"))
        self.assertEqual(result["status"],"sent",result)

    def test_tls_error_during_send(self):
        result=self.smtp(send_error=ssl.SSLError("lost during SMTP DATA"))
        self.assertEqual(result["status"],"uncertain",result)

    def test_distinct_long_titles(self):
        p,_,_,_=d.build_mock_digest_data()
        records=[]
        for i,ending in enumerate(["A","B"]):
            full="Long paper title "*18+ending
            cid=f"cand_{i+1:03d}"
            p[i]["candidateId"]=cid
            records.append(dict(candidateId=cid,title=full[:300],doi="",url="https://example.org/"+ending,_paper_key=d.paper_key("",full)))
        self.assertNotEqual(records[0]["_paper_key"],records[1]["_paper_key"])
        self.assertEqual(len(d.bind_and_backfill_pitches(p,records,logging.getLogger())),2)

    def test_reselection_clears_old_decision(self):
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{"WATCHDOG_ENABLED":"0","WATCHDOG_REQUIRED":"0","STRICT_SECRET_PROMPTS":"0"}),patch("urllib.request.urlopen",side_effect=AssertionError("offline")):
            t=Path(tmp)
            src=t/"latest.jsonl"
            src.write_text("".join(json.dumps(dict(title="Test article "+x,doi="10.1234/"+x,url="https://doi.org/10.1234/"+x,abstract="Sample abstract text for document "+x))+"\n" for x in "ab"),encoding="utf8")
            for i in [1,2]:
                p,c,r,v=d.build_mock_digest_data()
                p[0]["candidateId"]=f"cand_{i:03d}"
                cl=Mock(provider="offline",model="test")
                cl.generate.side_effect=[json.dumps(batch[:1]) for batch in (p,c,r,v)]
                with patch.object(d,"build_client",return_value=cl):
                    rc=d.main(["--candidates",str(src),"--output-dir",str(t/str(i)),"--reviewed-db",str(t/"db"),"--google-search","off","--no-fetch-methods"]+(["--force"] if i==2 else []))
                self.assertEqual(rc,0)
                self.assertEqual(json.loads((t/str(i)/"01_pitches.json").read_text(encoding="utf8"))[0]["sourceApiRef"]["doi"],"10.1234/"+"ab"[i-1])
            entry=d.load_reviewed_db(t/"db")["doi:10.1234/a"]
            self.assertEqual(entry["decision"],"not_selected",entry)
            self.assertFalse(entry.get("pitchId") or entry.get("score"))

if __name__=="__main__":
    logging.disable(logging.CRITICAL)
    unittest.main(verbosity=2)


def setUpModule():
    from prompt_fixtures import install_test_settings
    install_test_settings()
