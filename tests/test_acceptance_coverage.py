"""An execution receipt proves a run. The verifier attests to its coverage."""
import json
import sqlite3
from unittest.mock import patch
from hashlib import sha256
import unittest

from ai_squad.v2 import delivery_service as service
from ai_squad.v2.delivery import DeliveryLedger
from ai_squad.v2.dispatch import digest
import test_delivery as flow
import test_check_repair as repair
import test_stage as stage
import test_delivery_service as supervisor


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
        self.capture("test")

    def capture(self, action):
        f = self.f
        self.gap = f.until("investigation")
        self.job, self.receipt = next((j, r) for j, r in f.ledger.rows() if j["action"] == action)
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
        def withdraw_during_read(*args):
            artifact.unlink()
            return self.f.checks.integration(*args)

        with patch.object(check, "integration", withdraw_during_read):
            self.assertFalse(check.proof_current(projection))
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

    def test_unchanged_assessment_requires_evidence_at_write(self):
        f = self.f
        f.doCleanups()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.rules["directory"] = str(f.root)
        f.worker.broken = False
        f.checks.test_coverage = service._coverage_reader(self.binding)
        self.capture("assess")
        artifact = self.record(self.names)
        f.until("acceptance", 1)
        projected = [j for j, _ in f.ledger.rows() if j["action"] == "project"][-1]
        check = service._Checks.__new__(service._Checks)
        check.test_coverage = f.checks.test_coverage
        check.ledger = f.ledger
        check.binding = self.binding
        self.assertTrue(check.proof_current(projected))
        artifact.unlink()
        self.assertFalse(check.proof_current(projected))
        f.until("investigation", 1)

    def test_stage_without_publisher_compares_same_coverage(self):
        f = self.f
        f.doCleanups()
        f.setUp()
        self.addCleanup(f.doCleanups)
        gates = stage.Gates()
        gates.setUp()
        self.addCleanup(gates.doCleanups)
        self.rules["directory"] = str(f.root)
        self.binding.update(engine=f.config, github=gates.f.policy, stage=gates.policy, worker={})
        f.checks.test_coverage = service._coverage_reader(self.binding)
        f.checks.stage = adapter = repair.Checks()
        adapter.failures.clear()
        submit = adapter.submit
        with patch.object(adapter, "submit", lambda *args: dict(submit(*args), digest=None)):
            self.capture("test")
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        before = []
        for job, receipt in f.ledger.rows():
            if job["action"] == "provision" and job["packet"]["phase"] == "test":
                break
            before.append((job, receipt))
        preview = service._Preview(self.binding, 1, before, db)
        preview.checks.integration = f.checks.integration
        preview.profile = {"worker": "tester"}
        with patch.object(preview, "available", return_value=True):
            preview._evaluation(f.tracker.items["issue"], run=True)
        projected, = preview.reservations["issue"]
        self.assertEqual(projected["id"], job["id"])
        self.assertEqual(projected["packet"], digest(job["packet"]))
        for expected in ("investigation", "acceptance"):
            if expected == "acceptance":
                self.record(self.names)
            preview = service._Preview(self.binding, 1, f.ledger.rows(), db)
            preview.checks.integration = f.checks.integration
            view = preview._evaluation(f.tracker.items["issue"], run=False)
            self.assertEqual(view["state"], expected)
            self.assertEqual(f.until(expected, 1)["last_result"], view["last_result"])
            self.assertFalse(preview.operations)

    def test_shadow_detects_replacement_even_when_operations_match(self):
        fixture = supervisor.Supervisor()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        binding = fixture.binding
        binding["acceptance"] = dict(directory=str(self.f.root), requirements={"ABC-1": self.names})

        def evaluate(preview, item, run):
            # Keep the simulated upstream observation and all operations constant.
            return self.f.scan()["outcomes"]["issue"]

        with patch.object(service._Preview, "_evaluation", evaluate):
            self.record(self.names)
            original = service.propose(fixture.state, binding, 100)
            original.pop("reservations")
            binding["comparison"] = original
            self.assertTrue(service.shadow(fixture.state, binding)["matches"])
            self.record(self.names, value=b"updated")
            comparison = service.shadow(fixture.state, binding)
            self.assertFalse(comparison["matches"])
            current = comparison["proposed"]["items"]["ABC-1"]["decision"]
            previous = original["items"]["ABC-1"]["decision"]
            self.assertEqual(current["operations"], previous["operations"])
            self.assertNotEqual(current["coverage"], previous["coverage"])
        self.assertFalse(fixture.jira.posts)

    def test_split_write_recovery_checks_evidence_after_final_grant_read(self):
        fixture = supervisor.Supervisor()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.jira.oauth()
        fixture.jira.empty_screen = fixture.jira.lost = True
        del fixture.binding["jira"]["write_credential"]
        fixture.binding["acceptance"] = dict(directory=str(self.f.root), requirements={"ABC-1": self.names})
        supervisor.write(fixture.registry, fixture.document)
        fixture.grant["binding"] = digest(fixture.binding)
        fixture.prepare()

        def cycle():
            return service._scan(fixture.registry, fixture.document, "ABC", 1)["states"].get("ABC-1")

        artifact = None
        for _ in range(18):
            if cycle() == "acceptance":
                break
            for j, r in service._rows(fixture.folder, "ABC"):
                if j["action"] == "test" and r and r["status"] == "pass" and artifact is None:
                    self.scope = digest([fixture.binding["engine"]["approval"], self.names, j, r])
                    self.path = self.f.root / (self.scope + ".json")
                    artifact = self.record(self.names)
        else:
            self.fail("no pending acceptance")
        fixture.jira.lost = False
        count = len(fixture.jira.posts)
        original = service._Checks.proof_current
        withdrawn = []

        def pending_proof():
            preview = service.propose(fixture.state, fixture.binding, 100)
            return preview["items"]["ABC-1"]["decision"]["coverage"]

        previous = pending_proof()
        artifact.unlink()
        self.assertNotEqual(previous, pending_proof())
        self.record(self.names)
        self.assertEqual(previous, pending_proof())
        self.assertEqual(len(fixture.jira.posts), count)

        def during_grant(check, job, **kwargs):
            if job["action"] == "project" and job["packet"]["intent"]["projection"]["state"] == "acceptance":
                grant = kwargs["final_fence"]

                def revoke():
                    result = grant()
                    if artifact.exists():
                        artifact.unlink()
                        withdrawn.append(True)
                    return result

                kwargs["final_fence"] = revoke
            return original(check, job, **kwargs)

        with patch.object(service._Checks, "proof_current", during_grant):
            self.assertEqual(cycle(), "held")
        self.assertEqual(withdrawn, [True])
        self.assertEqual(len(fixture.jira.posts), count)
        self.record(self.names)
        self.assertEqual(cycle(), "acceptance")
        self.assertEqual(len(fixture.jira.posts), count + 2)
        cycle()
        self.assertEqual(len(fixture.jira.posts), count + 2)

    def test_attestation_replaced_or_removed_during_artifact_hash(self):
        original = service.service.file_hash
        for mode in ("replace", "remove", "artifact"):
            self.record(self.names)

            def change(path):
                result = original(path)
                if mode == "replace":
                    self.record(self.names, value=b"replacement")
                elif mode == "remove":
                    self.path.unlink()
                else:
                    path.write_bytes(b"mutated")
                return result

            with self.subTest(mode=mode), patch.object(service.service, "file_hash", change):
                self.assertEqual(self.f.checks.test_coverage(self.job, self.receipt), (None, self.names))

    def test_final_authorization_follows_all_artifact_hashes(self):
        self.record(self.names)
        self.f.until("acceptance", 1)
        projection = [j for j, _ in self.f.ledger.rows() if j["action"] == "project"][-1]
        check = service._Checks.__new__(service._Checks)
        check.test_coverage = self.f.checks.test_coverage
        check.ledger = self.f.ledger
        check.binding = self.binding
        check.integration = self.f.checks.integration
        events = []
        original = service.service.file_hash

        def observe(path):
            events.append("read")
            return original(path)

        def revoked():
            events.append("grant")
            return False

        with patch.object(service.service, "file_hash", observe):
            self.assertFalse(check.proof_current(projection, final_fence=revoked))
        self.assertEqual(events, ["read", "read", "grant"])
