"""Exercise the same state transitions used by the two GitHub workflows."""
import json
import logging
import os
import smtplib
import sys
import tempfile
import unittest
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import fetch_candidates as fc
import run_digest_pipeline as pipeline
import send_email
from ledger import read_ledger, reconcile_batch, write_json
from paper_identity import paper_key
from upgrade_data import upgrade


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "candidates"
        self.data.mkdir()
        self.digests = self.root / "digests"
        self.queue = self.digests / "pending_queue.json"
        self.db = self.digests / "reviewed_papers.json"
        self.latest = self.data / "latest.jsonl"
        self.links = self.data / "latest_links.json"
        self.args = ["--candidates", str(self.latest), "--reviewed-db", str(self.db),
                     "--pending-queue", str(self.queue), "--output-dir", str(self.root/"report")]
        env = patch.dict(os.environ, {"WATCHDOG_ENABLED":"0","WATCHDOG_REQUIRED":"0",
                                      "STRICT_SECRET_PROMPTS":"0"})
        env.start()
        self.addCleanup(env.stop)
        offline = patch("urllib.request.urlopen",side_effect=AssertionError("offline"))
        offline.start()
        self.addCleanup(offline.stop)

    def harvest(self, rows):
        with patch.object(fc,"fetch_crossref",return_value=rows), patch.object(
                fc,"setup_logger",return_value=logging.getLogger("offline")):
            rc = fc.main(["--publish-latest","--apis","crossref","--output-dir",str(self.data),
                          "--seen-db",str(self.data/"seen_keys.txt"),"--digest-state-dir",str(self.digests),
                          "--output-format","md","--min-score","0","--top-k","1"])
        self.assertEqual(rc,0)
        self.assertEqual(pipeline.main(self.args+["--enqueue-only","--identity-links",str(self.links)]),0)
        return list(read_ledger(self.queue).values())

    @staticmethod
    def paper(pmid,doi="",title="Example study"):
        return fc.CandidatePaper(doi,title,"Example Journal","2026-01-01","An independent sample abstract.",
                                 "https://example.org/article",sources=["crossref"],pmid=pmid)

    def test_three_week_release_cycle(self):
        self.assertEqual(len(self.harvest([self.paper("101")])),1)
        mock = Mock(provider="test", model="offline")
        p,c,r,v = pipeline.build_mock_digest_data()
        p[0]["candidateId"]="cand_001"
        mock.generate.side_effect=[json.dumps(stage[:1]) for stage in (p,c,r,v)]
        with patch.object(pipeline,"build_client",return_value=mock):
            self.assertEqual(pipeline.main(self.args+["--no-fetch-methods","--google-search","off"]),0)
        self.assertEqual(mock.generate.call_count,4)
        self.assertTrue((self.root/"report"/"digest.html").exists())
        # New DOI on a previously reviewed paper must not consume the sole ranking slot.
        rows=self.harvest([self.paper("101","10.1234/a"),self.paper("102",title="Other study")])
        self.assertEqual([r["pmid"] for r in rows],["102"])
        self.assertEqual(read_ledger(self.db)["pmid:101"]["doi"],"10.1234/a")
        rows=self.harvest([self.paper(None,"10.1234/a")])
        self.assertEqual([r["pmid"] for r in rows],["102"])

    def test_empty_then_seen_link(self):
        self.assertEqual(self.harvest([]),[])
        self.assertEqual(self.latest.read_bytes(),b"")
        self.harvest([self.paper(None,"10.1234/a")])
        previous=self.latest.read_bytes()
        rows=self.harvest([self.paper("101","10.1234/a")])
        self.assertEqual(self.latest.read_bytes(),previous)
        self.assertEqual(rows[0]["pmid"],"101")
        self.assertEqual(len(self.harvest([self.paper("101")])),1)

    def test_fifo_retry_metadata(self):
        pending={"pmid:101":{"pmid":"101","_transient_retries":2},"pmid:102":{"pmid":"102"}}
        reconcile_batch([{"doi":"10.1234/x","pmid":"101"}],pending,{}, {})
        self.assertEqual(list(pending),["pmid:101","pmid:102"])
        self.assertEqual(pending["pmid:101"]["_transient_retries"],2)
        self.assertEqual(pending["pmid:101"]["doi"],"10.1234/x")

    def test_no_fuzzy_historical_match(self):
        key=paper_key("","Same")
        write_json(self.db,{key:{"title":"Same","reviewed":True}})
        write_json(self.queue,{"doi:10.1234/x":{"doi":"10.1234/x"}})
        self.latest.write_text("\n".join(json.dumps(r) for r in [
            {"title":"Same","pmid":"101"},{"title":"Same","pmid":"102"},
            {"doi":"10.1234/x","pmid":"103"}]),encoding="utf8")
        self.assertEqual(upgrade(self.root)["ambiguous_titles"],1)
        self.assertNotIn("pmid",read_ledger(self.queue)["doi:10.1234/x"])
        upgrade(self.root,apply=True)
        self.assertNotIn("pmid",read_ledger(self.db)[key])
        self.assertEqual(read_ledger(self.queue)["doi:10.1234/x"]["pmid"],"103")

    def test_old_key_stays_stable(self):
        key=paper_key("","Same")
        write_json(self.db,{key:{"title":"Same","reviewed":True,"score":4}})
        self.latest.write_text(json.dumps({"title":"Same","pmid":"101"}))
        upgrade(self.root,apply=True,once=True)
        self.assertTrue(upgrade(self.root,apply=True,once=True)["already_applied"])
        self.assertEqual(self.harvest([self.paper("101","10.1234/a")]),[])
        self.assertEqual(read_ledger(self.db)[key]["score"],4)

    def test_broken_input(self):
        self.latest.write_text("{")
        self.assertFalse(upgrade(self.root,apply=True)["applied"])
        self.queue.parent.mkdir(exist_ok=True)
        self.queue.write_text("[]")
        with self.assertRaises(ValueError):
            read_ledger(self.queue)

    def _capture_delivery(self, recipients, port=465):
        """Exercise production sending and stdlib serialization without a socket."""
        sender = "bot@example.org"
        msg = send_email.build_email_message("Digest", sender, recipients, "Example", "<p>Example</p>")
        server = smtplib.SMTP(local_hostname="localhost")
        server.ehlo_or_helo_if_needed = Mock()
        server.ehlo = Mock()
        server.starttls = Mock()
        server.login = Mock()
        server.docmd = Mock(return_value=(221, b"bye"))
        server.sendmail = Mock(return_value={})
        cls = "SMTP_SSL" if port == 465 else "SMTP"
        with patch.object(smtplib, cls, return_value=server):
            rc, result = send_email.send_via_smtp(msg, recipients, "smtp.invalid", port, sender, "offline")
        self.assertEqual(rc, 0)
        self.assertEqual(result["accepted_ids"], [send_email.recipient_id(r) for r in recipients])
        server.sendmail.assert_called_once()
        source, envelope, wire = server.sendmail.call_args.args[:3]
        self.assertEqual(source, sender)
        self.assertEqual(envelope, recipients)
        parsed = BytesParser(policy=policy.default).parsebytes(wire)
        self.assertIsNone(parsed["Bcc"])
        self.assertIsNone(parsed["Cc"])
        return parsed, wire

    def test_smtp_envelope_privacy(self):
        recipients = ["a@example.org", "b@example.org"]
        for port in (465, 587):
            with self.subTest(port=port):
                parsed, wire = self._capture_delivery(recipients, port)
                self.assertEqual(str(parsed["To"]), "Undisclosed recipients:;")
                self.assertEqual(parsed["To"].addresses, ())
                for addr in recipients:
                    self.assertNotIn(addr.encode(), wire)

    def test_single_recipient_to_header(self):
        parsed, _ = self._capture_delivery(["a@example.org"], 587)
        self.assertEqual(str(parsed["To"]), "a@example.org")

    def test_message_metadata(self):
        ids = set()
        for recipients in (["a@example.org"], ["a@example.org", "b@example.org"]):
            parsed, _ = self._capture_delivery(recipients)
            self.assertEqual(len(parsed.get_all("Date")), 1)
            self.assertIsNotNone(parsedate_to_datetime(str(parsed["Date"])).tzinfo)
            self.assertEqual(len(parsed.get_all("Message-ID")), 1)
            mid = str(parsed["Message-ID"])
            self.assertTrue(mid.startswith("<") and mid.endswith("@example.org>"))
            ids.add(mid)
        self.assertEqual(len(ids), 2)

    def test_cli_removes_empty_and_duplicate_recipients(self):
        md = self.root / "digest.md"
        md.write_text("Example", encoding="utf8")
        with patch.object(smtplib, "SMTP_SSL") as smtp:
            smtp.return_value.send_message.return_value = {}
            rc = send_email.main([
                "--md", str(md), "--subject", "Digest", "--smtp-host", "smtp.invalid",
                "--smtp-port", "465", "--smtp-user", "bot@example.org", "--smtp-pass", "offline",
                "--from-addr", "bot@example.org", "--to", "a@example.org, , A@example.org,b@example.org,"
            ])
            self.assertEqual(rc, 0)
            send = smtp.return_value.send_message
            send.assert_called_once()
            self.assertEqual(send.call_args.kwargs["to_addrs"], ["a@example.org", "b@example.org"])


def setUpModule():
    from prompt_fixtures import install_test_settings
    install_test_settings()
