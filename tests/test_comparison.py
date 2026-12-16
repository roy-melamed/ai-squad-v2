from copy import deepcopy
import unittest

from ai_squad.v2.comparison import compare
from ai_squad.v2.dispatch import digest, plan


class Paired(unittest.TestCase):
    def setUp(self):
        self.key = "P-1"
        self.rows = {self.key: dict(id="10", owner="review", status_id="10", unknown=False,
                                    dependencies=[], assignee="agents", comments=[
                                        dict(author="human", id="9", created="1", updated="1", text="Check")
                                    ])}
        self.policy = dict(project="P", holds=[], human=[], completed={}, routes={self.key: dict(
            id="10", stages=["10"], worker="review", requires=[], links=[], criterion="criterion",
            request="Check", prior=[], instruction="Inspect the release evidence.")})
        self.prior = dict(action="assess", target="review", reason="eligible",
                          revision=digest(self.rows[self.key]), legacy_revision="old-1",
                          explanation="Current approved question.", receipts={})
        self.source = dict(project="P", watermark=digest(self.rows), items={self.key: self.prior})
        self.cap = {"review": ["assess"]}

    def inspect(self):
        return compare(self.policy, self.source, self.rows, {self.key}, self.cap)

    def test_same_watermark_and_explicit_differences(self):
        self.assertTrue(self.inspect()["matches"])
        for field in ("target", "action", "reason"):
            old = self.prior[field]
            self.prior[field] = "other"
            result = self.inspect()
            self.assertFalse(result["matches"])
            record = result["paired"][self.key]
            self.assertEqual(record["previous"][field], "other")
            self.assertEqual(record["proposed"][field], old)
            self.prior[field] = old

    def test_stale_watermark_project_and_revision(self):
        for bad in (dict(watermark="old"), dict(project="Q"), dict(items={}),
                    dict(items={self.key:dict(self.prior, revision="stale")})):
            with self.assertRaises(ValueError):
                compare(self.policy, dict(self.source, **bad), self.rows, {self.key}, self.cap)

    def test_previously_delivered_action_never_replays(self):
        self.prior.update(issue="10", triggers=["9"], action=None, target=None, reason="already reserved",
                          receipts={"different-legacy-id": dict(action="inspect", target="review")})
        result = self.inspect()
        self.assertTrue(result["matches"])
        self.assertEqual(result["queue"], [])
        live = dict(self.policy, consumed=self.source["items"])
        self.assertEqual(plan(live, self.rows, {self.key}, self.cap, [])["queue"], [])
        fresh = deepcopy(self.rows)
        fresh[self.key]["comments"][0]["id"] = "11"
        self.assertEqual(len(plan(live, fresh, {self.key}, self.cap, [])["queue"]), 1)


    def test_receipt_survives_unrelated_edits_and_missing_identity_fails_closed(self):
        self.prior.update(issue="10", triggers=["9"], receipts={"old-id": {"action": "inspect"}})
        live = dict(self.policy, consumed=self.source["items"])
        for change in ({"updated": "different"}, {"labels": ["new"]}):
            self.rows[self.key].update(change)
            self.assertEqual(plan(live, self.rows, {self.key}, self.cap, [])["queue"], [])
        self.prior.pop("triggers")
        self.assertEqual(plan(live, self.rows, {self.key}, self.cap, [])["queue"], [])
        self.source["watermark"] = digest(self.rows)
        self.prior["revision"] = digest(self.rows[self.key])
        with self.assertRaises(ValueError):
            self.inspect()
