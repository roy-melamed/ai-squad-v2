"""An execution receipt proves a run. The verifier attests to its coverage."""
import json
from hashlib import sha256
import unittest

from ai_squad.v2 import delivery_service as service
from ai_squad.v2.delivery import DeliveryLedger
from ai_squad.v2.dispatch import digest
import test_delivery as flow


class Coverage(unittest.TestCase):
    def setUp(self):
        self.f = f = flow.DeliveryTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.names = ["simulation", "external response"]
        self.rules = {"directory": str(f.root), "requirements": {"issue": self.names}}
        self.binding = dict(engine=f.config, stage={}, holds=[],
                            jira={"routes": {"issue": {"authorized": True}}}, acceptance=self.rules)
        f.checks.test_coverage = service._coverage_reader(self.binding)
        self.gap = f.until("investigation")
        self.job, self.receipt = next((j, r) for j, r in f.ledger.rows() if j["action"] == "test")
        self.scope = digest([f.config["approval"], self.names, self.job, self.receipt])
        self.path = f.root / (self.scope + ".json")

    def record(self, names, *, value=b"fixture", status="pass", scope=None):
        artifact = sha256(value).hexdigest()
        file = self.f.root / artifact
        file.write_bytes(value)
        file.chmod(0o600)
        checks = {key: dict(status=status, artifact=artifact) for key in names}
        self.path.write_text(json.dumps(dict(scope=scope or self.scope, checks=checks)))
        self.path.chmod(0o600)
        return file

    def test_partial_pass_does_not_ask_owner_or_repeat_work(self):
        f = self.f
        self.assertEqual(self.gap["owner"], "coord")
        self.assertIsNone(self.gap["question"])
        self.record(["simulation"])
        state = f.until("investigation", 1)
        self.assertEqual(state["next_action"], "Verify required evidence for external response")
        f.ledger = DeliveryLedger(f.root, "demo", existing=True)
        self.assertFalse(f.scan()["sent"])
        self.assertEqual(len([j for j in f.worker.calls if j["action"] == "test"]), 1)
        self.assertEqual(len([j for j, _ in f.ledger.rows() if j["action"] == "investigation"]), 1)
        self.record(self.names)
        self.assertIn("/coverage/", f.until("acceptance", 1)["last_result"])
        self.assertFalse(f.scan()["sent"])

    def test_changes_invalidate_owner_reply(self):
        self.record(self.names)
        f = self.f
        before = f.until("acceptance", 1)
        f.tracker.items["issue"]["replies"] = [
            dict(id="sample", author="person", verified=True, decision="accept",
                 question=before["question"]["id"], revision=before["candidate"])]
        file = self.record(self.names, value=b"replacement")
        after = f.until("acceptance", 1)
        self.assertNotEqual(before["question"]["id"], after["question"]["id"])
        f.tracker.items["issue"]["replies"][0].update(question=after["question"]["id"])
        f.until("accepted", 1)
        file.write_bytes(b"changed")
        f.until("investigation", 1)

    def test_split_jira_delivery_rechecks_evidence(self):
        artifact = self.record(self.names)
        self.f.until("acceptance", 1)
        check = service._Checks.__new__(service._Checks)
        check.test_coverage = self.f.checks.test_coverage
        check.ledger = self.f.ledger
        check.binding = self.binding
        check.integration = self.f.checks.integration
        projection = [j for j, _ in check.ledger.rows() if j["action"] == "project"][-1]
        self.assertTrue(check.proof_current(projection))
        artifact.unlink()
        self.assertFalse(check.proof_current(projection))
        self.record(self.names, value=b"new proof")
        self.assertFalse(check.proof_current(projection))

    def test_invalid_untrusted_or_unrelated_records(self):
        for args in (dict(value=b""), dict(status=True), dict(status="fail"), dict(scope="other")):
            self.record(self.names, **args)
            self.f.until("investigation", 1)
        self.record(self.names + ["unplanned"])
        self.f.until("investigation", 1)
        self.record(self.names).chmod(0o644)
        self.f.until("investigation", 1)
        self.record(self.names)
        self.path.chmod(0o644)
        self.f.until("investigation", 1)
        self.path.chmod(0o600)
        self.path.write_text('{"checks":{}, "checks":{}}')
        self.f.until("investigation", 1)

    def test_coverage_is_bound_to_exact_job_receipt_and_requirements(self):
        self.record(self.names)
        read = self.f.checks.test_coverage
        for field in ("id", "project", "outcome", "revision", "worker", "packet"):
            self.assertIsNone(read(self.job, dict(self.receipt, **{field: "other"}))[0])
        self.assertIsNone(read(dict(self.job, revision="other"), self.receipt)[0])
        self.names.append("extra")
        self.f.until("investigation", 1)

    def test_cannot_omit_active_route_or_use_invalid_names(self):
        for requirements in ({}, {"other": ["a"]}, {"issue": []}, {"issue": ["a", "a"]},
                             {"issue": ["a\nb"]}, {"issue": [123]}):
            with self.assertRaises(ValueError):
                service._coverage_policy(dict(self.binding, acceptance=dict(self.rules, requirements=requirements)))
        del self.binding["acceptance"]
        with self.assertRaises(ValueError):
            service._coverage_policy(self.binding)
