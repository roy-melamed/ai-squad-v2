"""Only a reported, retired investigation on the verified merge can cross generations."""
import json
from pathlib import Path
import tempfile
import unittest

from ai_squad.v2 import successor, service
from ai_squad.v2.dispatch import digest


class FrozenGap(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.plan = dict(key="EX-1", issue="1", project="EX", repository="org/example", prior_generation="before",
                         approval="approval", criterion="demo", expected="local", revision="merge")
        self.failure = dict(issue="1", check="startup", status="fail", revision="merge",
                            observation=self.pin("observation", "service unavailable"))
        self.plan["failed_check"] = self.pin("failed", self.failure)
        self.rows = []

        def add(op, rev="base", packet=None, local=False, **result):
            job = dict(id=str(len(self.rows)), action=op, outcome="EX-1", project="EX", revision=rev, criterion="demo",
                       packet=dict(input_revision="base", repository="org/example", generation="before",
                                   operation=op, **(packet or {})))
            receipt = None if local else dict(job, status="pass", native_id="7", evidence="result", **result)
            self.rows.append((job, receipt))
            return job, receipt

        def work(phase, rev, **values):
            binding = dict(principal=phase, lease=phase, session=phase)
            add("provision", rev, binding=binding)
            job, receipt = add(phase, rev, dict(binding=binding, **values), lease=phase, session=phase)
            _, retired = add("retire", rev, dict(binding=binding, work=job["id"]), lease=phase, session=phase)
            return job, receipt, retired

        add("freeze", "approval", dict(approval="approval", expected="local"), local=True)
        add("input", local=True)
        _, repair, _ = work("repair", "base")
        repair["candidate"] = "head"
        _, pub = add("publish", "head", dict(repair=repair))
        _, review, _ = work("review", "head")
        add("attest", "head", dict(review=review, published=pub))
        manifest = dict(review=dict(id=7, state="APPROVED"), head="head", baseline="base", frozen="merge",
                        branch="stage", pull=7)
        common = dict(verified=True, protected=True, baseline="base", digest=digest(manifest))
        _, self.stage = add("stage", "head", dict(review=dict(review, attested=True)), **common)
        self.stage["native_id"] = "merge"
        self.proof = dict(common, checks="pass", manifest=manifest, revision="head", frozen="merge")
        job, test, _ = work("test", "merge", integration=self.proof)
        _, gap, retired = work("investigate", "merge", integration=self.proof,
                               coverage_scope=digest(["approval", ["startup"], job, test]),
                               gap=dict(source=job["id"], missing=["startup"]))
        self.view = dict(state="held", owner="dispatcher", question=None, last_result="result", candidate="merge")
        intent = dict(project="EX", outcome="EX-1", revision="base", projection=self.view)
        _, report = add("project", packet=dict(intent=intent), observed=intent)
        self.plan.update(assessment=digest(gap), retirement=digest(retired), report=digest(report))

    def pin(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value))
        path.chmod(0o600)
        return dict(path=str(path), sha256=service.file_hash(path))

    def check(self):
        return successor._frozen_gap(self.plan, self.rows, ["startup"], "dispatcher")

    def test_reported_gap(self):
        self.assertEqual(self.check()[0]["projection"], self.view)

    def test_refused_or_uncertain_effects(self):
        for i, (work, receipt) in enumerate(self.rows):
            if receipt:
                for changed in (None, dict(receipt, status="refused")):
                    self.rows[i] = work, changed
                    with self.assertRaises(ValueError):
                        self.check()
                self.rows[i] = work, receipt

    def test_edited_observation(self):
        (self.root / "observation").write_text("changed")
        with self.assertRaises(ValueError):
            self.check()

    def test_missing_retirement(self):
        self.rows.pop(-2)
        with self.assertRaises(ValueError):
            self.check()

    def test_duplicate_stage(self):
        self.rows.append(next(row for row in self.rows if row[0]["action"] == "stage"))
        with self.assertRaises(ValueError):
            self.check()

    def test_changed_protection_or_revision(self):
        for obj, key, value in [(self.stage, "protected", False), (self.stage, "verified", False),
                                (self.proof, "frozen", "other"), (self.view, "state", "accepted"),
                                (self.proof, "checks", "pending"), (self.plan, "report", "other")]:
            old = obj[key]
            obj[key] = value
            with self.assertRaises(ValueError):
                self.check()
            obj[key] = old


class ArchivedRework(unittest.TestCase):
    def setUp(self):
        from copy import deepcopy
        from ai_squad.v2.delivery import _key
        original = FrozenGap("test_reported_gap")
        original.setUp()
        self.addCleanup(original.doCleanups)
        self.rows, self.plan = original.rows, original.plan
        (p, provision), (j, ack) = deepcopy(self.rows[2:4])
        binding = dict(principal="repair", lease="expired", session="old")
        p.update(id="prior-provision")
        provision.update(p, binding=binding)
        j.update(id="first")
        j["packet"].update(attempt=1, binding=binding, references=[])
        ack.update(j, status="received", lease="expired", session="old")
        ack.pop("candidate")
        investigation = dict(j, action="investigation", id="stall",
                             packet=dict(j["packet"], operation="investigation", work="first",
                                         reason="acknowledged worker stalled"))
        pin = _key(j, ack)
        self.engine = dict(max_repairs=2, local_rework={"EX-1": pin})
        self.rows[3][0]["packet"].update(attempt=2, references=["local-rework/" + pin])
        self.rows[2:2] = [(p, provision), (j, ack), (investigation, None)]

    def check(self, probe=None):
        return successor._frozen_gap(self.plan, self.rows, ["startup"], "dispatcher",
                                     old_engine=self.engine, archived_ack=probe)

    def test_confirmed_replacement_and_exact_archive(self):
        requests = []
        self.assertTrue(self.check(lambda *args: requests.append(args) is None))
        self.assertEqual(requests, [("before", *self.rows[3])])
        self.assertEqual(self.rows[3][1]["status"], "received")

    def test_missing_or_live_worker(self):
        for probe in (None, lambda *_: False):
            with self.assertRaises(ValueError):
                self.check(probe)

    def test_unverified_replacement(self):
        self.rows[6][0]["packet"]["references"] = []
        with self.assertRaises(ValueError):
            self.check(lambda *_: True)

    def test_old_attempt_was_published(self):
        self.rows[8][0]["packet"]["attempt"] = 1
        with self.assertRaises(ValueError):
            self.check(lambda *_: True)

    def test_another_ack_or_refusal(self):
        for status in ("received", "refused"):
            self.rows[6][1]["status"] = status
            with self.assertRaises(ValueError):
                self.check(lambda *_: True)

    def test_changed_ack(self):
        self.rows[3][1]["native_id"] = "changed"
        with self.assertRaises(ValueError):
            self.check(lambda *_: True)
