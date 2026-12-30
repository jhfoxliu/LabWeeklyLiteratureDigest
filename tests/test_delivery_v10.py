"""Historical offline regression cases."""
import sys, tempfile, json, unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import delivery_state as ds

a,b="a@example.org","b@example.org"
A,B=map(ds.recipient_id,(a,b))

class DeliveryV10(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.path=self.root/"digest_sample"/"delivery_status.json"
        self.path.parent.mkdir()

    def write(self,**extra):
        record=dict(email_status="failed",email_recipients=[a,b],issue_status="sent")
        record.update(extra)
        self.path.write_text(json.dumps(record),encoding="utf8")

    def test_no_automatic_retry_for_unknown_outcome(self):
        self.write(email_uncertain=[a],email_refused_retryable={a:450,b:450})
        ids,_=ds.select_attempts(self.path,[a,b])
        self.assertNotIn(A,ids)
        self.assertIn(B,ids)

    def test_pending_cannot_override_uncertain(self):
        self.write(email_status="pending",email_uncertain_ids=[A])
        ids,_=ds.select_attempts(self.path,[a,b])
        self.assertEqual(ids,[B])

    def test_only_unknown_outcomes_pause(self):
        self.write(email_uncertain=[a],email_accepted=[b])
        ids,_=ds.select_attempts(self.path,[a,b])
        self.assertEqual(ids,[])
        self.assertEqual(ds.collect_targets(self.root),[])
        self.assertEqual(ds.select_attempts(self.path,[a,b],allow_uncertain=True)[0],[A])

    def test_invalid_accepted_scalar_not_migrated(self):
        self.write(email_accepted=a,email_refused_retryable={a:450,b:450})
        original=self.path.read_bytes()
        with self.assertRaises(ValueError):
            ds.migrate_legacy_dir(self.root)
        self.assertEqual(original,self.path.read_bytes())

    def test_invalid_refusal_scalar_flagged(self):
        self.write(email_refused_permanent=a)
        self.assertEqual(ds.audit_legacy(self.root)[0].get("error"),"invalid_status")

    def test_legitimate_per_recipient_retry(self):
        self.write(email_accepted=[a],email_refused_retryable={b:450})
        self.assertEqual(ds.select_attempts(self.path,[a,b])[0],[B])

if __name__=="__main__":
    unittest.main(verbosity=2)
