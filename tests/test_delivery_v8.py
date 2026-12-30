"""Historical offline regression cases."""
import sys, json, tempfile, unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import delivery_state as ds
a,b,c = [x+"@example.org" for x in "abc"]
A,B,C = map(ds.recipient_id,[a,b,c])

class Delivery(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.s=self.root/"digest_test"/"delivery_status.json"
        ds.init_status(self.s,"digest_test",False,[a,b],True)

    def attempt(self, recipients, result, code):
        ids,_=ds.select_attempts(self.s,recipients)
        ds.mark_inflight(self.s,ids)
        path=self.root/"result.json"
        path.write_text(json.dumps(result),encoding="utf8")
        return ds.record_result(self.s,path,code,ids,recipients)

    def test_success_restores_only_B(self):
        state=self.attempt([a],{"accepted_ids":[A]},0)
        self.assertEqual(state["email_status"],"unresolved_recipients")
        ids,_=ds.select_attempts(self.s,[a,b,c],allow_unresolved=True)
        self.assertEqual(ids,[B])

    def test_permanent_refusal_does_not_block_B(self):
        state=self.attempt([a],{"refused_permanent_ids":{A:{"code":550}}},3)
        self.assertIn(B,state["email_unresolved_ids"])
        ids,_=ds.select_attempts(self.s,[a,b,c],allow_unresolved=True)
        self.assertEqual(ids,[B],state)

    def test_permanent_refusal_plus_removed_retry_does_not_loop(self):
        self.attempt([a,b],{"refused_permanent_ids":{A:{"code":550}},"refused_retryable_ids":{B:{"code":450}}},1)
        ids,state=ds.select_attempts(self.s,[a])
        self.assertEqual(ids,[])
        self.assertNotIn("digest_test",ds.collect_targets(self.root),state)

    def test_two_distinct_lists_are_paused(self):
        self.s.write_text(json.dumps(dict(email_status="pending",email_recipients=[a,b],email_recipient_ids=[A,B,C],email_accepted=[a])),encoding="utf8")
        ids,state=ds.select_attempts(self.s,[a,b,c])
        self.assertEqual(ids,[])
        self.assertEqual(state["email_status"],"uncertain")
        self.assertEqual(state["email_recipient_ids"],[A,B])

    def test_empty_legacy_scope_conflicts_with_new_ids(self):
        self.s.write_text(json.dumps(dict(email_status="pending",email_recipients=[],email_recipient_ids=[C])),encoding="utf8")
        ids,state=ds.select_attempts(self.s,[c])
        self.assertEqual(ids,[],state)
if __name__=="__main__":
    unittest.main(verbosity=2)
