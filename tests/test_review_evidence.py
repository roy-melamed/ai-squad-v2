"""A completed check is context for a new verdict, never an approval."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from ai_squad.v2 import delivery
import test_check_repair as repair
import test_delivery as flow
import test_integration as git


class Evidence(unittest.TestCase):
    def setUp(self):
        self.f = f = flow.DeliveryTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.gate = f.checks.stage = f.checks.publish = f.checks.attest = repair.Checks()
        self.gate.failures.clear()
        submit = self.gate.submit

        def with_manifest(job, current):
            result = submit(job, current)
            if job["action"] == "stage":
                result["digest"] = None  # The fixture integration returns no manifest.
            return result

        self.gate.submit = with_manifest
        f.worker.review_fails = True
        self.scan()
        rejected, = self.results("review")
        published, = self.results("publish")
        self.assertEqual(rejected["status"], "fail")
        self.assertEqual(len(self.results("investigation")), 1)
        self.plan = dict(rejection=rejected["id"], prior=delivery._key(rejected), publication=published["id"],
                         base="base", head="fixed-1", checks={"lint": {"id": 22}})
        self.gate.supplement = lambda p, r: deepcopy(self.plan)
        self.gate.supplement_current = lambda value: value == self.plan
        f.config["review_supplements"] = {"issue": delivery._key(self.plan)}
        f.worker.review_fails = False

    def results(self, name):
        return [r or j for j, r in self.f.ledger.rows() if j["action"] == name]

    def scan(self, count=25):
        for _ in range(count):
            report = self.f.scan()
            self.assertFalse(report["errors"], report)

    def switch_to_correction(self):
        self.f.config.pop("review_supplements")
        first = next((j, r) for j, r in self.f.ledger.rows() if j["action"] == "review")
        self.f.config["review_corrections"] = {"issue": delivery._key(self.results("publish")[0], *first)}

    def test_uncertain_merge_cannot_be_replaced_by_another_publication(self):
        self.gate.lost_merge = True
        errors = [error for _ in range(16) for error in self.f.scan()["errors"]]
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0].endswith(": uncertain stage"))
        self.assertEqual(len(self.results("stage")), 1)
        self.switch_to_correction()
        self.scan(12)
        self.assertEqual(len(self.results("publish")), 1)
        self.assertEqual(len(self.results("repair")), 1)

    def test_supplement_reservation_blocks_correction(self):
        self.scan(1)
        self.assertTrue(self.results("provision")[-1]["packet"]["review_supplement"])
        self.switch_to_correction()
        self.scan(8)
        self.assertEqual(len(self.results("repair")), 1)

    def test_correction_reservation_blocks_supplement(self):
        self.switch_to_correction()
        self.scan(1)
        self.assertEqual(self.results("provision")[-1]["packet"]["phase"], "repair")
        self.f.config.pop("review_corrections")
        self.f.config["review_supplements"] = {"issue": delivery._key(self.plan)}
        self.scan(8)
        self.assertEqual(len(self.results("review")), 1)
        self.assertFalse(self.results("attest"))

    def test_new_review_only_then_frozen_test(self):
        self.scan()
        first, fresh = self.results("review")
        self.assertEqual(fresh["packet"]["review_supplement"], self.plan)
        self.assertNotEqual(first["session"], fresh["session"])
        self.assertIn(first["evidence"], fresh["packet"]["references"])
        self.assertEqual(self.results("attest")[0]["packet"]["review"], fresh)
        self.assertEqual(len(self.results("repair")), 1)
        self.assertEqual(len(self.results("publish")), 1)
        self.assertEqual(len(self.results("stage")), 1)
        self.assertEqual(len(self.results("test")), 1)
        self.assertEqual(self.results("test")[0]["revision"], "frozen-fixed-1")
        self.assertEqual(self.f.tracker.writes[-1]["projection"]["state"], "acceptance")

    def test_wrong_check_or_wrong_rejection(self):
        for update in (dict(checks={}), dict(prior="different"), dict(head="changed"),
                       dict(publication="other"), dict(base="different")):
            with patch.dict(self.plan, update):
                self.scan(2)
        self.assertEqual(len(self.results("review")), 1)
        self.assertFalse(self.results("attest"))

    def test_recomputed_digest_does_not_authorize_wrong_scope(self):
        for field in ("rejection", "prior", "publication", "head", "base"):
            with patch.dict(self.plan, {field: "other"}):
                self.f.config["review_supplements"]["issue"] = delivery._key(self.plan)
                self.scan(2)
        self.assertEqual(len(self.results("review")), 1)
        self.assertFalse(self.results("attest"))

    def test_discovered_reviewer_recovers_without_reopening_the_pull(self):
        self.f.worker.bindings["fresh"] = dict(
            project=self.f.config["project"], repository=self.f.config["repository"],
            worker="spare", principal="reviewer", session="direct", lease="fresh",
            verified=True, capabilities=["review"])
        self.scan(1)
        self.assertEqual(self.results("review")[-1]["worker"], "spare")
        with patch.object(self.gate, "supplement", side_effect=AssertionError):
            self.scan()
        self.assertFalse(self.f.worker.bindings)
        self.assertEqual(len(self.results("review")), 2)
        self.assertEqual(len(self.results("stage")), 1)
        self.assertEqual(self.f.tracker.writes[-1]["projection"]["state"], "acceptance")

    def test_service_and_shadow_check_same_evidence(self):
        from ai_squad.v2.delivery_service import _Checks, _Preview
        import sqlite3
        import test_stage as stage
        gates = stage.Gates()
        gates.setUp()
        self.addCleanup(gates.doCleanups)
        binding = dict(engine=self.f.config, github=gates.f.policy, stage=gates.policy, worker={}, publication={},
                       holds=[], jira={"routes": {"issue": {"authorized": True}}},
                       acceptance=dict(directory=str(self.f.root), requirements={"issue": ["integration"]}))
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        with patch.object(stage.ProtectedStage, "supplement", return_value=self.plan) as check:
            preview = _Preview(binding, 1, self.f.ledger.rows(), db)
            view = preview._evaluation(self.f.tracker.items["issue"], run=False)
            check.assert_called_once()
            self.assertEqual(view["next_action"], "review")
        self.scan(1)
        job = self.results("provision")[-1]
        checks = _Checks.__new__(_Checks)
        checks.binding = binding
        checks.stage = self.gate
        self.assertTrue(checks.supplement_current(job))
        self.assertFalse(checks.supplement_current(dict(job, revision="other")))
        self.f.config["review_supplements"].clear()
        self.assertFalse(checks.supplement_current(job))

    def test_shadow_proposes_frozen_test_without_enabling_repairs(self):
        from ai_squad.v2.delivery_service import _Preview
        import sqlite3
        import test_stage as stage
        self.scan()
        self.assertFalse(self.f.config.get("repair_failed_checks"))
        rows = []
        for job, receipt in self.f.ledger.rows():
            if job["action"] == "provision" and job["packet"]["phase"] == "test":
                break
            rows.append((job, receipt))
        gates = stage.Gates()
        gates.setUp()
        self.addCleanup(gates.doCleanups)
        binding = dict(engine=self.f.config, github=gates.f.policy, stage=gates.policy, worker={}, publication={},
                       holds=[], jira={"routes": {"issue": {"authorized": True}}},
                       acceptance=dict(directory=str(self.f.root), requirements={"issue": ["integration"]}))
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        preview = _Preview(binding, 1, rows, db)
        preview.checks.integration = self.f.checks.integration
        preview.profile = {"worker": "tester"}
        with patch.object(preview, "available", return_value=True):
            preview._evaluation(self.f.tracker.items["issue"], run=True)
        operation, = preview.operations["issue"]
        self.assertEqual((operation["action"], operation["phase"]), ("provision", "test"))

    def test_changed_after_approval_blocks_merge(self):
        submit = self.gate.submit

        def change_after_approval(job, current):
            result = submit(job, current)
            if job["action"] == "attest":
                self.gate.supplement_current = lambda _: False
            return result

        with patch.object(self.gate, "submit", change_after_approval):
            self.scan()
        self.assertEqual(len(self.results("attest")), 1)
        self.assertFalse(self.results("stage"))
        self.assertFalse(self.results("test"))

    def test_second_failure_is_terminal(self):
        self.f.worker.review_fails = True
        self.scan()
        self.assertEqual(len(self.results("review")), 2)
        self.assertEqual(len(self.results("repair")), 1)
        self.assertFalse(self.results("attest"))
        self.assertFalse(self.results("test"))

    def test_evidence_changes_after_reservation(self):
        self.scan(1)
        with patch.object(self.gate, "supplement_current", side_effect=[True, False]):
            self.scan(1)
        self.scan()
        self.assertEqual(len(self.results("review")), 2)
        self.assertEqual(self.results("review")[-1]["status"], "refused")
        self.assertEqual(len([j for j in self.f.worker.calls if j["action"] == "review"]), 1)
        self.assertFalse(self.f.worker.bindings)
        self.assertFalse(self.results("attest"))

    def test_lost_reply_only_allows_readback(self):
        self.f.worker.ack_phase = "review"
        self.f.worker.withhold = True
        self.scan(8)
        self.assertFalse(self.results("attest"))
        self.f.worker.withhold = False
        self.scan()
        self.assertEqual(len(self.results("review")), 2)
        self.assertEqual(len(self.results("attest")), 1)

    def test_changed_after_review_blocks_approval(self):
        self.scan(2)
        self.assertEqual(self.results("review")[-1]["status"], "pass")
        with patch.object(self.gate, "supplement_current", return_value=False):
            self.scan(4)
        self.assertFalse(self.results("attest"))
        self.assertFalse(self.results("stage"))

    def test_changed_before_send_closes_unused_lease(self):
        self.scan(1)
        with patch.object(self.gate, "supplement_current", return_value=False):
            self.scan(2)
        self.scan()
        self.assertEqual(len(self.results("review")), 1)
        self.assertFalse(self.f.worker.bindings)
        self.assertFalse(self.results("attest"))


class ProtectedChecks(unittest.TestCase):
    def test_exact_published_pull_and_checks(self):
        fixture = repair.Evidence()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        gates = fixture.gates
        job = gates.job
        failed = dict(job["packet"]["review"], status="fail", id="rejected")
        publication = dict(job, action="publish", status="pass", id="published",
                           native_id=str(gates.pr["number"]), evidence=gates.pr["html_url"])
        fixture.row["conclusion"] = "success"
        plan = gates.stage.supplement(publication, failed)
        self.assertTrue(gates.stage.supplement_current(plan))
        with patch.dict(fixture.row, id=900):
            self.assertFalse(gates.stage.supplement_current(plan))
        for row, change in [(fixture.row, dict(conclusion="failure")), (fixture.row, dict(app={"id": 1})),
                            (gates.pr["head"], dict(sha=git.BASE)), (gates.pr, dict(draft=True)),
                            (gates.pr["base"], dict(ref="main"))]:
            with patch.dict(row, change), self.assertRaises(ValueError):
                gates.stage.supplement_current(plan)
        self.assertFalse(gates.writes)
