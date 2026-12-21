"""Check failures must never stand in for a merge or a review verdict."""
import unittest
from unittest.mock import patch

import test_delivery as flow
import test_integration as git
import test_stage as stage


class Evidence(unittest.TestCase):
    def setUp(self):
        gates = self.gates = stage.Gates()
        gates.setUp()
        self.addCleanup(gates.doCleanups)
        self.job = gates.job
        self.job["packet"]["review"]["attested"] = True
        gates.responses[git.REVIEWS][0]["body"] = f"Technical PASS {git.HEAD}\nReservation reservation"
        gates.pr.update(html_url=git.URL.split("#")[0], mergeable_state="blocked")
        self.data = gates.responses[git.runs(git.HEAD)]
        self.row = self.data["check_runs"][0]
        self.row["conclusion"] = "failure"

    def test_required_failure_only(self):
        stage = self.gates.stage
        self.assertEqual(stage.failed_checks(self.job)["checks"]["build"]["id"], 20)
        for change in [dict(status="in_progress"), dict(conclusion="neutral"),
                       dict(conclusion="cancelled"), dict(conclusion="skipped"),
                       dict(conclusion="success"), dict(name="optional")]:
            with patch.dict(self.row, change):
                self.assertIsNone(stage.failed_checks(self.job))
        self.assertFalse(self.gates.writes)

    def test_all_required_approvals(self):
        rule = self.gates.responses[git.RULES]["required_pull_request_reviews"]
        with patch.dict(rule, required_approving_review_count=2), self.assertRaises(ValueError):
            self.gates.stage.failed_checks(self.job)

    def test_wrong_provenance_fails_closed(self):
        for record, change in [
            (self.gates.decision, dict(reviewDecision="CHANGES_REQUESTED")),
            (self.gates.decision, dict(reviewDecision="REVIEW_REQUIRED")),
            (self.gates.decision["reviewThreads"]["nodes"][0], dict(isResolved=False)),
            (self.row, dict(app={"id": 7})), (self.row, dict(head_sha=git.BASE)),
            (self.data, dict(total_count=200)), (self.row, dict(id=21)),
            (self.gates.pr["head"], dict(ref="another")),
            (self.gates.pr["base"], dict(ref="main")),
            (self.job["packet"]["review"], dict(attested=False)),
            (self.gates.responses[git.REVIEWS][0], dict(body="PASS")),
            (self.gates.responses[git.BRANCH]["commit"], dict(sha=git.HEAD)),
        ]:
            with patch.dict(record, change), self.assertRaises(ValueError):
                self.gates.stage.failed_checks(self.job)
        self.assertFalse(self.gates.writes)


class Checks:
    def __init__(self):
        self.calls = []
        self.failures = {"fixed-1"}
        self.lost_merge = False

    def ready(self, job):
        return job["revision"] not in self.failures or job["action"] != "stage"

    def submit(self, job, current):
        assert current()
        self.calls.append((job["action"], job["revision"]))
        if job["action"] == "stage":
            if self.lost_merge:
                return None
            return flow.receipt(job, protected=True, verified=True, baseline="base",
                                native_id="frozen-" + job["revision"], evidence="fixture://integration")
        return flow.receipt(job, evidence="fixture://" + job["revision"])

    def readback(self, job):
        return None

    def failed_checks(self, job):
        head = job["revision"]
        if head in self.failures:
            return dict(url="fixture://" + head, base="base", head=head, checks={"lint": {"id": 42}})


class Correction(unittest.TestCase):
    def setUp(self):
        f = self.f = flow.DeliveryTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.config.update(repair_failed_checks=True, max_repairs=2)
        self.gate = f.checks.stage = f.checks.publish = f.checks.attest = Checks()

    def scan(self, n=25):
        for _ in range(n):
            r = self.f.scan()
            self.assertEqual(r["errors"], [], r)

    def records(self, action):
        return [j for j, _ in self.f.ledger.rows() if j["action"] == action]

    def exhausted(self):
        from ai_squad.v2.delivery import _key
        self.f.worker.review_fails = True
        self.scan()
        rows = self.f.ledger.rows()
        publication = [r for j, r in rows if j["action"] == "publish"][-1]
        job, rejected = [(j, r) for j, r in rows if j["action"] == "review"][-1]
        self.assertEqual(rejected["status"], "fail")
        self.assertEqual(len(self.records("repair")), 2)
        return _key(publication, job, rejected)

    def test_investigated_review_correction_is_exact_and_one_shot(self):
        pin = self.exhausted()
        self.f.config["review_corrections"] = {"issue": "a" * 64}
        self.scan(3)
        self.assertEqual(len(self.records("repair")), 2)
        self.f.worker.review_fails = False
        submit = self.gate.submit

        def with_manifest(job, current):
            result = submit(job, current)
            if job["action"] == "stage":
                result["digest"] = None  # This fixture has no manifest.
            return result

        self.gate.submit = with_manifest
        self.f.config["review_corrections"]["issue"] = pin
        self.scan()
        repairs = self.records("repair")
        self.assertEqual(len(repairs), 3)
        self.assertEqual(repairs[-1]["revision"], "base")
        self.assertIn("fixed-2", repairs[-1]["packet"]["exclude_revisions"])
        self.assertEqual(repairs[-1]["packet"]["references"][-1], "review-correction/" + pin)
        self.assertEqual(self.gate.calls, [("publish", "fixed-1"), ("publish", "fixed-2"),
                                         ("publish", "fixed-3"), ("attest", "fixed-3"), ("stage", "fixed-3")])
        self.assertEqual([j["revision"] for j in self.records("test")], ["frozen-fixed-3"])

    def test_rejection_after_investigation_stays_open(self):
        self.f.config["review_corrections"] = {"issue": self.exhausted()}
        self.scan()
        self.assertEqual(len(self.records("repair")), 3)
        self.assertEqual(len(self.records("review")), 3)
        self.assertEqual(self.records("test"), [])
        self.assertEqual(self.gate.calls[-1], ("publish", "fixed-3"))
        self.assertEqual(self.f.scan()["outcomes"]["issue"]["state"], "investigation")

    def test_once_then_fresh_review(self):
        self.scan()
        self.assertEqual(self.gate.calls, [("publish", "fixed-1"), ("attest", "fixed-1"),
                                          ("publish", "fixed-2"), ("attest", "fixed-2"),
                                          ("stage", "fixed-2")])
        self.assertEqual(len(self.records("check-failure")), 1)
        self.assertEqual([j["revision"] for j in self.records("repair")], ["base", "base"])
        packet = self.records("repair")[-1]["packet"]
        self.assertTrue(packet["references"][-1].startswith("check-failure/"))
        self.assertIn("fixed-1", packet["exclude_revisions"])
        self.assertEqual([j["revision"] for j in self.records("review")], ["fixed-1", "fixed-2"])
        self.gate.failures.clear()
        self.scan(3)
        self.assertEqual(len(self.gate.calls), 5)

    def test_budget(self):
        self.f.config["max_repairs"] = 1
        self.scan()
        self.assertEqual(len(self.records("investigation")), 1)
        self.assertEqual(len(self.records("repair")), 1)
        self.assertFalse(self.records("stage"))

    def test_default_waits(self):
        del self.f.config["repair_failed_checks"]
        self.scan()
        self.assertFalse(self.records("check-failure"))
        self.assertEqual(len(self.records("repair")), 1)

    def test_uncertain_merge_is_never_repaired(self):
        self.gate.failures.clear()
        self.gate.lost_merge = True
        self.scan()
        self.assertEqual(len(self.records("stage")), 1)
        self.gate.failures.add("fixed-1")
        self.scan(3)
        self.assertFalse(self.records("check-failure"))
        self.assertEqual(len(self.records("repair")), 1)

    def test_service_checks_pinned_failure(self):
        from ai_squad.v2.delivery_service import _Checks
        self.scan()
        checks = _Checks.__new__(_Checks)
        checks.binding = {"engine": self.f.config}
        checks.stage = self.gate
        checks.ledger = self.f.ledger
        job = self.records("repair")[-1]
        self.assertTrue(checks.failure_current(job))
        self.gate.failures.clear()
        self.assertFalse(checks.failure_current(job))
        self.gate.failures.add("fixed-1")
        del job["packet"]["failed_check"]
        self.assertFalse(checks.failure_current(job))

    def test_failure_cleared_at_reservation(self):
        reserve = self.f.ledger.reserve
        def after(job):
            result = reserve(job)
            if job["action"] == "repair" and job["packet"].get("failed_check"):
                self.gate.failures.clear()
            return result
        with patch.object(self.f.ledger, "reserve", after):
            self.scan()
        self.assertEqual(len(self.records("repair")), 2)
        self.assertEqual([j["action"] for j in self.f.worker.calls].count("repair"), 1)
        self.assertFalse(self.records("stage"))

        self.assertFalse(self.f.worker.bindings)
        self.assertFalse([j for j in self.f.ledger.pending() if j["action"] == "repair"])

    def test_denied_direct_discovery_does_not_retire_unclaimed_worker(self):
        from ai_squad.v2.delivery import _Cycle
        worker = self.f.worker
        discover = worker.discover
        def existing(project, repository):
            result = discover(project, repository)
            if self.records("check-failure"):
                result.append(dict(project=project, repository=repository, worker="spare",
                                   principal="spare", session="direct", lease="unused",
                                   verified=True, capabilities=["repair"]))
            return result
        with patch.object(worker, "discover", existing):
            self.test_failure_cleared_at_reservation()
        self.assertEqual(self.records("repair")[-1]["worker"], "spare")
        cycle = _Cycle(self.f.config, self.f.ledger, self.f.tracker, worker, self.f.checks, 1, {})
        self.assertEqual(cycle._active_leases(), 0)

    def test_recover_denial_before_cleanup(self):
        from ai_squad.v2.delivery import _Cycle
        reserve = self.f.ledger.reserve
        def after(job):
            result = reserve(job)
            if job["action"] == "repair" and job["packet"].get("failed_check"):
                self.gate.failures.clear()
            return result
        original = _Cycle._retirement
        def interrupt(cycle, item, job, run):
            if job["action"] == "provision" and job["packet"].get("failed_check"):
                raise KeyboardInterrupt()
            return original(cycle, item, job, run)
        with patch.object(self.f.ledger, "reserve", after), patch.object(_Cycle, "_retirement", interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.scan()
        self.assertTrue(self.f.worker.bindings)
        self.scan()
        self.assertFalse(self.f.worker.bindings)

    def test_matching_native_id_does_not_retire_active_worker(self):
        worker = self.f.worker
        send = worker.send
        def received(job, packet):
            if job["action"] == "repair" and packet.get("failed_check"):
                binding = packet["binding"]
                return flow.receipt(job, "received", native_id="local-denial/" + job["id"],
                                    lease=binding["lease"], session=binding["session"])
            return send(job, packet)
        with patch.object(worker, "send", received):
            self.scan()
        self.assertTrue(self.f.worker.bindings)
        self.assertEqual(len([j for j in self.f.ledger.pending() if j["action"] == "repair"]), 1)

    def test_rejected_provision_releases_capacity(self):
        reserve = self.f.ledger.reserve
        def after(job):
            result = reserve(job)
            if job["action"] == "provision" and job["packet"].get("failed_check"):
                self.gate.failures.clear()
            return result
        with patch.object(self.f.ledger, "reserve", after):
            self.scan()
        self.assertFalse(self.f.worker.bindings)
        self.assertFalse([j for j in self.f.ledger.pending() if j["action"] == "provision"])
        denied = [r for j, r in self.f.ledger.rows() if j["action"] == "provision"
                  and j["packet"].get("failed_check")]
        self.assertEqual([r["status"] for r in denied], ["refused"])
        self.assertTrue(denied[0]["native_id"].startswith("local-denial/"))

    def test_second_correction_rechecks_original_failure_and_retains_verdict(self):
        from ai_squad.v2.delivery_service import _Checks
        self.f.config["max_repairs"] = 3
        send = self.f.worker.send
        def correction(job, packet):
            result = send(job, packet)
            if job["action"] == "repair" and packet["attempt"] == 2:
                result.update(status="fail", evidence="rejected-correction")
            return result
        with patch.object(self.f.worker, "send", correction):
            self.scan(32)
        self.assertEqual(len(self.records("repair")), 3)
        job = self.records("repair")[-1]
        self.assertEqual(job["packet"]["references"][-1], "rejected-correction")
        checks = _Checks.__new__(_Checks)
        checks.binding = {"engine": self.f.config}
        checks.stage = self.gate
        checks.ledger = self.f.ledger
        self.assertTrue(checks.failure_current(job))
        self.gate.failures.clear()
        self.assertFalse(checks.failure_current(job))
        self.gate.failures.add("fixed-1")
        del job["packet"]["failed_check"]
        self.assertFalse(checks.failure_current(job))
        job["packet"]["references"].clear()
        self.assertFalse(checks.failure_current(job))

    def test_shadow_retains_uncertain_merge_as_readback(self):
        from ai_squad.v2.delivery_service import _Preview
        import sqlite3
        self.gate.failures.clear()
        self.gate.lost_merge = True
        self.scan()
        gates = stage.Gates()
        gates.setUp()
        self.addCleanup(gates.doCleanups)
        binding = dict(engine=self.f.config, github=gates.f.policy, stage=gates.policy, worker={}, publication={},
                       holds=[], jira={"routes": {"issue": {"authorized": True}}},
                       acceptance=dict(directory=str(self.f.root), requirements={"issue": ["integration"]}))
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        with patch.object(stage.ProtectedStage, "readback", side_effect=AssertionError):
            preview = _Preview(binding, 1, self.f.ledger.rows(), db)
            preview.recover()
        self.assertEqual([(op["action"], op["disposition"]) for op in preview.operations["issue"]],
                         [("stage", "readback")])

        before = [(j, r) for j, r in self.f.ledger.rows() if j["action"] != "stage"]
        with patch.object(stage.ProtectedStage, "ready", return_value=False):
            preview = _Preview(binding, 1, before, db)
            self.assertIsNone(preview._external({}, self.records("stage")[0], True))
            self.assertFalse(preview.operations)
        with patch.object(stage.ProtectedStage, "ready", return_value=True):
            preview = _Preview(binding, 1, before, db)
            job = self.records("stage")[0]
            from types import SimpleNamespace
            preview.checks.existing = SimpleNamespace(candidate=lambda _: {}, current=lambda *_: False)
            preview._external({"id": "issue"}, job, True)
            self.assertFalse(preview.operations)
            self.assertNotIn(job["id"], preview.jobs)
            preview.checks.existing.current = lambda *_: True
            preview._external({"id": "issue"}, job, True)
            self.assertEqual(preview.jobs[job["id"]], (job, None))
            preview._external({}, job, True)
            self.assertEqual(len(preview.operations["issue"]), 1)

        test = dict(job, id="test-provision", action="provision", packet={"phase": "test"})
        preview.profile = {"worker": "tester"}
        with self.assertRaises(ValueError):
            preview._effect(test, None, preflight=lambda: False)
        preview._effect(test, None, preflight=lambda: True)
        self.assertEqual(preview.operations["issue"][-1]["phase"], "test")

    def test_read_error_retires_unused_worker(self):
        for _ in range(20):
            self.scan(1)
            if self.records("check-failure"):
                break
        provision = self.records("provision")[-1]
        self.assertIn("failed_check", provision["packet"])
        with patch.object(self.gate, "failed_checks", side_effect=ValueError("changed PR")):
            self.scan(3)
        self.assertFalse(self.f.worker.bindings)
        self.assertEqual(len(self.records("repair")), 1)
        self.assertEqual(sum(j["packet"]["work"] == provision["id"]
                             for j in self.records("retire")), 1)

        count = len(self.records("provision"))
        for _ in range(3):
            self.scan(2)
            with patch.object(self.gate, "failed_checks", return_value=None):
                self.scan(2)
        self.assertEqual(len(self.records("provision")), count)
        self.assertFalse(self.f.worker.bindings)

    def test_stale_before_send(self):
        for _ in range(20):
            self.scan(1)
            if self.records("check-failure"):
                break
        self.assertEqual(len(self.records("check-failure")), 1)
        self.gate.failures.clear()
        self.scan(4)
        self.assertEqual(len(self.records("repair")), 1)
        self.assertFalse(self.records("stage"))
