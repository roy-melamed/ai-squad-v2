import unittest
from unittest.mock import patch

from ai_squad.v2 import delivery
import test_review_evidence as review


class FrozenRetest(unittest.TestCase):
    def setUp(self):
        self.flow = review.Evidence()
        self.flow.setUp()
        self.addCleanup(self.flow.doCleanups)
        self.f = f = self.flow.f
        self.scan = self.flow.scan
        self.results = self.flow.results
        self.send = f.worker.send

    def select(self, status="fail"):
        def fail(job, packet):
            result = self.send(job, packet)
            if job["action"] == "test":
                result["status"] = status
            return result
        with patch.object(self.f.worker, "send", fail):
            self.scan()
        pair, = [(j, r) for j, r in self.f.ledger.rows() if j["action"] == "test"]
        self.pin = delivery._key(*pair)
        self.f.config["frozen_retests"] = {"issue": self.pin}

    def test_retest_is_bounded_and_preserves_protected_integration(self):
        self.select()
        self.scan(40)
        a, b = self.results("test")
        self.assertEqual((a["status"], b["status"]), ("fail", "pass"))
        self.assertNotEqual(a["session"], b["session"])
        self.assertEqual(a["packet"]["integration"], b["packet"]["integration"])
        self.assertIn(a["evidence"], b["packet"]["references"])
        self.assertEqual(b["packet"]["retest"], self.pin)
        self.assertEqual(self.results("project")[-1]["packet"]["intent"]["projection"]["state"], "acceptance")
        self.assertEqual(len(self.results("review")), 2)
        for phase in ("publish", "attest", "stage", "repair"):
            self.assertEqual(len(self.results(phase)), 1)

    def test_refusal_is_never_eligible(self):
        self.select("refused")
        self.scan(5)
        self.assertEqual(len(self.results("test")), 1)

    def test_another_failure_never_loops(self):
        self.select()
        def fail(job, packet):
            return dict(self.send(job, packet), status="fail")
        with patch.object(self.f.worker, "send", fail):
            self.scan()
        self.assertEqual(len(self.results("test")), 2)
        self.assertFalse(self.f.worker.bindings)
        self.assertEqual(self.f.tracker.items["issue"]["projection"]["state"], "investigation")

    def test_stale_result_or_other_issue(self):
        self.select()
        for plan in ({}, {"issue": "0"*64}, {"other": self.pin}):
            self.f.config["frozen_retests"] = plan
            self.scan(2)
        self.assertEqual(len(self.results("test")), 1)
        self.assertFalse(self.f.worker.bindings)

    def test_changed_evidence_or_blocked_dependency(self):
        self.select()
        original = self.f.checks.integration
        def changed(*args):
            return dict(original(*args), evidence="different")
        with patch.object(self.f.checks, "integration", changed):
            self.scan(2)
        with patch.dict(self.f.tracker.items["issue"], dependencies_ready=False):
            self.scan(2)
        self.assertEqual(len(self.results("test")), 1)
        self.assertFalse(self.f.worker.bindings)

    def test_acknowledged_run_does_not_replay(self):
        self.select()
        self.f.worker.ack_phase = "test"
        self.f.worker.withhold = True
        self.scan(10)
        self.assertEqual(self.results("test")[-1]["status"], "received")
        self.f.worker.withhold = False
        self.scan()
        self.assertEqual(len(self.results("test")), 2)
        self.assertEqual(self.f.tracker.items["issue"]["projection"]["state"], "acceptance")

    def test_pin_must_be_a_digest(self):
        for bad in ([], {"x": 123}, {"a": "wrong"}):
            with self.assertRaises(ValueError):
                delivery._config(dict(self.f.config, frozen_retests=bad), self.f.ledger)


    def test_loss_of_authority_retires_unused_lease(self):
        self.select()
        self.scan(1)
        self.assertTrue(self.f.worker.bindings)
        self.f.config["frozen_retests"].clear()
        self.scan(5)
        self.assertFalse(self.f.worker.bindings)
        self.f.config["frozen_retests"]["issue"] = self.pin
        self.scan()
        self.assertEqual(len(self.results("test")), 1)

    def test_last_moment_denial_records_no_worker_execution(self):
        self.select()
        self.scan(1)
        def withheld(job, packet):
            raise delivery.BeforeDispatchDenied()
        with patch.object(self.f.worker, "send", withheld):
            self.scan()
        self.scan()
        self.assertFalse(self.f.worker.bindings)
        self.assertEqual([r["status"] for r in self.results("test")], ["fail", "refused"])
        self.assertEqual(sum(j["action"] == "test" for j in self.f.worker.calls), 1)

    def test_service_boundary_rechecks_exact_failure(self):
        from ai_squad.v2.delivery_service import _Checks
        self.select()
        self.scan()
        check = _Checks.__new__(_Checks)
        check.ledger = self.f.ledger
        check.binding = dict(engine=self.f.config)
        check.integration = self.f.checks.integration
        retest = self.results("test")[-1]
        self.assertTrue(check.proof_current(retest))
        projection = self.results("project")[-1]
        self.assertTrue(check.proof_current(projection))
        with patch.dict(retest["packet"]["integration"], protected=1):
            self.assertFalse(check.proof_current(retest))
        with patch.object(check, "integration", return_value=dict(retest["packet"]["integration"], verified=1)):
            self.assertFalse(check.proof_current(projection))
            self.assertFalse(check.proof_current(retest))
        with patch.dict(retest["packet"], references=[]):
            self.assertFalse(check.proof_current(retest))
        self.f.config["frozen_retests"].clear()
        self.assertFalse(check.proof_current(retest))
        self.assertFalse(check.proof_current(projection))

    def test_retest_only_preview_matches_live_reservation(self):
        import sqlite3
        import test_stage as stage
        from ai_squad.v2.delivery_service import _Preview
        self.f.doCleanups()
        self.f.setUp()
        self.send = self.f.worker.send
        self.addCleanup(self.f.doCleanups)
        self.f.checks.stage = self.f.checks.attest = self.f.checks.publish = self.flow.gate
        self.select()
        self.assertFalse(self.f.config.get("review_supplements"))
        self.assertFalse(self.f.config.get("repair_failed_checks"))
        gates = stage.Gates()
        gates.setUp()
        self.addCleanup(gates.doCleanups)
        binding = dict(engine=self.f.config, github=gates.f.policy, stage=gates.policy, worker={}, publication={},
                       holds=[], jira={"routes": {"issue": {"authorized": True}}},
                       acceptance=dict(directory=str(self.f.root), requirements={"issue": ["integration"]}))
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        preview = _Preview(binding, 1, self.f.ledger.rows(), db)
        preview.checks.integration = self.f.checks.integration
        preview.profile = {"worker": "tester"}
        with patch.object(preview, "available", return_value=True):
            preview._evaluation(self.f.tracker.items["issue"], run=True)
        operation, = preview.operations["issue"]
        self.assertEqual((operation["action"], operation["phase"]), ("provision", "test"))
        self.scan(1)
        provision = self.results("provision")[-1]
        self.assertEqual(provision["id"], preview.reservations["issue"][0]["id"])
        self.assertEqual(provision["packet"]["retest"], self.pin)

    def test_ordinary_repair_still_excludes_prior_tester(self):
        import test_delivery as flow
        f = flow.DeliveryTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.config["max_repairs"] = 2
        send = f.worker.send
        def fail(job, packet):
            result = send(job, packet)
            if job["action"] == "test":
                result["status"] = "fail"
            return result
        f.worker.send = fail
        for _ in range(25):
            f.scan()
            tests = [j for j in f.worker.calls if j["action"] == "provision" and j["packet"]["phase"] == "test"]
            if len(tests) == 2:
                break
        self.assertEqual(len(tests), 2)
        self.assertIn("tester", tests[-1]["packet"]["exclude"])

    def test_drift_while_waiting_retires_only_after_readback(self):
        self.select()
        self.f.worker.ack_phase = "test"
        self.f.worker.withhold = True
        self.scan(3)
        self.assertEqual(self.results("test")[-1]["status"], "received")
        self.f.checks.integrated = False
        self.scan(3)
        self.assertTrue(self.f.worker.bindings)
        self.f.worker.withhold = False
        self.scan(8)
        self.assertFalse(self.f.worker.bindings)
        self.assertEqual(len(self.results("test")), 2)
        self.assertEqual(self.f.tracker.items["issue"]["projection"]["state"], "held")
