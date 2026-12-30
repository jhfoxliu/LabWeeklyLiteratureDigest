"""Historical offline regression cases."""
import sys, json, tempfile, unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import delivery_state as ds
c="c@example.org"
C=ds.recipient_id(c)

class Migration(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root=Path(t.name)

    def put(self, label, record):
        p=self.root/("digest_"+label)/"delivery_status.json"
        p.parent.mkdir()
        p.write_text(json.dumps(record),encoding="utf8")
        return p

    def test_empty_scope_with_refusal_after_migration(self):
        p=self.put("empty",dict(email_status="failed",email_recipients=[],email_refused_retryable={c:{"code":450}}))
        ds.migrate_legacy_dir(self.root)
        ids,_=ds.select_attempts(p,[c])
        self.assertEqual(ids,[])

    def test_empty_mixed_scope_with_refusal_on_forced_retry(self):
        p=self.put("mixed",dict(email_status="pending",email_recipients=[],email_recipient_ids=[C],email_refused_retryable_ids={C:{"code":450}}))
        ds.migrate_legacy_dir(self.root)
        ids,_=ds.select_attempts(p,[c],allow_uncertain=True)
        self.assertEqual(ids,[])

    def test_pending_without_scope_not_rescheduled(self):
        p=self.put("pending",dict(email_status="pending",email_recipients=[]))
        self.assertEqual(ds.select_attempts(p,[c])[0],[])
        self.assertEqual(ds.collect_targets(self.root),[])

    def test_invalid_json_does_not_leave_half_migrated_directory(self):
        first=self.put("a",dict(email_status="sent",email_recipients=[c]))
        bad=self.put("z",{})
        bad.write_text("{",encoding="utf8")
        before=first.read_bytes()
        try:
            ds.migrate_legacy_dir(self.root)
        except ValueError:
            self.assertEqual(before,first.read_bytes())
        else:
            self.assertIn("invalid_json",str(ds.audit_legacy(self.root)))

    def test_bad_status_shape_never_overwritten(self):
        p=self.put("wrong",[{"email_recipients":[c]}])
        original=p.read_bytes()
        try:
            ds.migrate_legacy_dir(self.root)
        except ValueError:
            pass
        self.assertEqual(p.read_bytes(),original)

    def test_sent_migration_idempotent(self):
        p=self.put("sent",dict(email_status="sent",email_recipients=[c],email_accepted=[c]))
        self.assertEqual(ds.migrate_legacy_dir(self.root),1)
        self.assertEqual(ds.migrate_legacy_dir(self.root),0)
        self.assertNotIn(c,p.read_text())
        self.assertEqual(ds.collect_targets(self.root),[])

if __name__=="__main__":
    unittest.main(verbosity=2)
