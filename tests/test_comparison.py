from copy import deepcopy
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3
import json

from ai_squad.v2.comparison import compare, observe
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


    def test_pre_export_edit_does_not_drop_older_delivery(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "queue"
            identity = dict(project="P", repository="org/p", root=root, site="example.invalid")
            target = dict(project=identity, role="review")
            receipt = dict(target=target, reservation="first", native_id="one", evidence="record")
            job = dict(id="first", target=target, operation=dict(
                issue=dict(item=self.key, project=identity), action="inspect", revision="earlier"))
            db = sqlite3.connect(path)
            try:
                db.executescript("""
                    CREATE TABLE metadata(key,value);
                    CREATE TABLE revisions(item,revision);
                    CREATE TABLE operations(id,state,body,receipt,result);
                """)
                db.execute("INSERT INTO metadata VALUES ('project',?)", (json.dumps(identity),))
                db.execute("INSERT INTO revisions VALUES (?,'old-1')", (self.key,))
                db.execute("INSERT INTO operations VALUES ('first','settled',?,?,?)",
                           (json.dumps(job), json.dumps(receipt), json.dumps(receipt)))
                db.commit()
            finally:
                db.close()
            self.source["checkpoint"] = "snapshot"
            binding = dict(predecessor=self.source, policy=self.policy, checkpoint="snapshot",
                           queue=str(path), repository=identity["repository"], jira=identity)
            with self.assertRaises(ValueError):
                observe(binding)
            self.prior.update(issue="10", triggers=["9"], action=None, target=None,
                              reason="already reserved", receipts={"first": dict(
                                  action="inspect", target="review", revision="earlier",
                                  receipt=digest(receipt))})
            self.rows[self.key].update(updated="later", labels=["extra"])
            self.prior["revision"] = digest(self.rows[self.key])
            self.source["watermark"] = digest(self.rows)
            result = compare(self.policy, observe(binding), self.rows, {self.key}, self.cap)
            self.assertTrue(result["matches"])
            self.assertEqual(result["queue"], [])
