from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ai_squad.v2.delivery import DeliveryLedger, scan_once


def receipt(job, status="pass", **extra):
    return {**deepcopy(job), "status": status, "native_id": "native-" + job["id"],
            "evidence": "fixture://" + job["id"], **extra}


class Tracker:
    def __init__(self, config):
        self.config = config
        self.items = {"issue": {
            "id": "issue", "revision": "base", "criterion": "criterion", "expected": "one seat",
            "owner": "owner-role", "authorized": True, "held": False, "dependencies_ready": True,
            "source": "0", "projection": None, "question": None, "replies": [],
        }}
        self.results = {}
        self.writes = []
        self.lose = False

    def read(self):
        return deepcopy({"project": self.config["project"], "repository": self.config["repository"],
                         "watermark": str(len(self.writes)), "complete": True,
                         "outcomes": list(self.items.values())})

    def apply(self, job, intent):
        assert job["id"] not in self.results
        item = self.items[job["outcome"]]
        assert (item["source"], item["revision"]) == (intent["source"], intent["revision"])
        self.writes.append(deepcopy(intent))
        item["projection"] = deepcopy(intent["projection"])
        item["source"] = str(len(self.writes))
        result = self.results[job["id"]] = receipt(job, observed=intent)
        if self.lose:
            self.lose = False
            return None
        return result

    def readback(self, job):
        return self.results.get(job["id"])


class Worker:
    def __init__(self, config):
        self.config = config
        self.results = {}
        self.bindings = {}
        self.calls = []
        self.provision_loss = False
        self.withhold = False
        self.broken = True
        self.review_fails = False
        self.ack_phase = None

    def discover(self, project, repository):
        assert (project, repository) == (self.config["project"], self.config["repository"])
        return list(self.bindings.values())

    def provision(self, job):
        phase = job["packet"]["phase"]
        principal = {"assess": "checker", "repair": "author", "review": "reviewer", "test": "tester", "investigate": "auditor"}[phase]
        binding = {"project": job["project"], "repository": self.config["repository"],
                   "worker": phase + "-worker", "session": job["id"], "lease": "lease-" + job["id"],
                   "principal": principal, "verified": True, "capabilities": [phase]}
        self.bindings[binding["lease"]] = binding
        result = self._record(job, binding=binding)
        if self.provision_loss:
            self.provision_loss = False
            return None
        return result

    def _record(self, job, status="pass", **extra):
        assert job["id"] not in self.results
        self.calls.append(job)
        result = self.results[job["id"]] = receipt(job, status, **extra)
        return result

    def send(self, job, packet):
        assert packet == job["packet"]
        binding = packet["binding"]
        fields = {key: binding[key] for key in ("session", "lease")}
        if job["action"] == "repair":
            fields["candidate"] = "fixed-" + str(packet["attempt"])
        failed = ((job["action"] == "assess" and self.broken)
                  or (job["action"] == "review" and self.review_fails))
        result = self._record(job, "fail" if failed else "pass", **fields)
        if self.ack_phase == job["action"]:
            return {**result, "status": "received"}
        return result

    def retire(self, job):
        binding = job["packet"]["binding"]
        del self.bindings[binding["lease"]]
        return self._record(job, session=binding["session"], lease=binding["lease"])

    def readback(self, job):
        return None if self.withhold else self.results.get(job["id"])


class Checks:
    approved = True
    integrated = True

    def authorize(self, config, snapshot):
        return {**{key: config[key] for key in ("project", "repository", "approval", "generation")},
                "verified": self.approved, "writer": True, "evidence": "fixture://approval"}

    def integration(self, config, outcome, candidate, review):
        if self.integrated:
            return {"verified": True, "project": config["project"], "repository": config["repository"],
                    "outcome": outcome["id"], "revision": candidate, "review": review["native_id"],
                    "checks": "pass", "protected": True, "baseline": outcome["revision"], "frozen": "frozen-" + candidate,
                    "evidence": "fixture://integration"}
        return None


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.config = {"project": "demo", "repository": "repo", "approval": "prd", "generation": "grant",
                       "human": "person", "coordinator": "coord", "max_repairs": 1, "capacity": 1,
                       "next_check_seconds": 60, "investigation_seconds": 300}
        self.ledger = DeliveryLedger(self.root, "demo")
        self.tracker = Tracker(self.config)
        self.worker = Worker(self.config)
        self.checks = Checks()
        self.now = 1

    def scan(self):
        self.now += 1
        return scan_once(self.config, self.ledger, self.tracker, self.worker, self.checks, lambda: self.now)

    def until(self, state, limit=20):
        for _ in range(limit):
            report = self.scan()
            self.assertEqual(report["errors"], [], report)
            if report["outcomes"]["issue"]["state"] == state:
                return report["outcomes"]["issue"]
        self.fail(report)

    def _lose_setup(self):
        from ai_squad.v2.delivery import _key
        original = self.worker.provision
        lost = []

        def lose(job):
            if job["packet"]["phase"] != "review":
                return original(job)
            lost.append(job)

        self.worker.provision = lose
        for _ in range(12):
            self.scan()
            if lost:
                break
        job, = lost
        self.config["review_setups"] = {"issue": _key(job)}
        self.worker.closed_setup = lambda query: query == job
        return original, lost

    def test_closed_review_setup_recovers_exactly_once(self):
        original, lost = self._lose_setup()
        self.worker.provision = original
        self.ledger = DeliveryLedger(self.root, "demo", existing=True)
        self.until("acceptance")
        again = self.scan()
        self.assertFalse(again["sent"])
        self.assertEqual(again["closed_setups"], [lost[0]["id"]])
        self.assertIn((lost[0], None), self.ledger.rows())
        self.assertEqual([j["action"] for j in self.worker.calls if j["action"] == "review"], ["review"])

    def test_no_third_setup_or_replay(self):
        from ai_squad.v2.delivery import _key
        _, lost = self._lose_setup()
        self.worker.closed_setup = lambda query: True
        for _ in range(6):
            self.scan()
        self.assertEqual(len(lost), 2)
        self.assertNotEqual(lost[0]["id"], lost[1]["id"])
        self.assertEqual(lost[0]["packet"], lost[1]["packet"])
        self.config["review_setups"]["issue"] = _key(lost[1])
        self.scan()
        self.assertEqual(len(lost), 2)

    def test_uncertain_or_changed_setup_stays_held(self):
        _, lost = self._lose_setup()
        self.worker.closed_setup = lambda query: False
        self.scan()
        self.worker.closed_setup = lambda query: True
        self.config["review_setups"]["issue"] = "0" * 64
        self.scan()
        self.config.pop("review_setups")
        self.scan()
        self.assertEqual(len(lost), 1)

    def test_lost_provision_and_projection_recover_before_independent_review_and_test(self):
        self.worker.provision_loss = self.tracker.lose = True
        first = self.scan()
        self.assertEqual(len(self.worker.calls), 1)
        self.assertEqual(first["outcomes"]["issue"]["state"], "held")
        self.worker.withhold = True
        self.ledger = DeliveryLedger(self.root, "demo", existing=True)
        self.scan()
        self.assertEqual(len(self.worker.calls), 1)
        self.worker.withhold = False
        view = self.until("acceptance")
        work = [job for job in self.worker.calls if job["action"] in ("assess", "repair", "review", "test")]
        self.assertEqual([(job["action"], job["revision"]) for job in work],
                         [("assess", "base"), ("repair", "base"), ("review", "fixed-1"), ("test", "frozen-fixed-1")])
        self.assertEqual(len({job["packet"]["binding"]["principal"] for job in work[1:]}), 3)
        self.assertEqual(len(self.worker.bindings), 0)
        self.assertEqual(view["candidate"], "frozen-fixed-1")
        item = self.tracker.items["issue"]
        reply = {"id": "reply", "author": "person", "verified": True, "question": view["question"]["id"],
                 "revision": "frozen-fixed-1", "decision": "accept"}
        item["replies"] = [{**reply, "id": "stale", "revision": "base"}, reply]
        self.until("accepted", 2)
        writes = len(self.tracker.writes)
        self.ledger = DeliveryLedger(self.root, "demo", existing=True)
        self.assertEqual(self.scan()["sent"], [])
        self.assertEqual(len(self.tracker.writes), writes)
        item["replies"] = []
        self.assertEqual(self.scan()["outcomes"]["issue"]["state"], "held")

    def test_conforming_requires_no_repair_and_active_follows_ack(self):
        self.worker.broken = False
        self.worker.ack_phase = "assess"
        self.scan()
        self.assertEqual(self.scan()["outcomes"]["issue"]["state"], "active")
        self.assertEqual(self.tracker.items["issue"]["projection"]["owner"], "assess-worker")
        self.until("acceptance")
        self.assertEqual([job["action"] for job in self.worker.calls], ["provision", "assess", "retire"])

    def test_ci_blocks_frozen_test_then_review_failure_exhausts_bound(self):
        self.checks.integrated = False
        for _ in range(12):
            self.scan()
        self.assertNotIn("test", [job["action"] for job in self.worker.calls])
        self.assertEqual(self.tracker.items["issue"]["projection"]["next_action"],
                         "current CI and protected integration")
        self.checks.integrated = True
        self.until("acceptance")

        self.tracker.items["issue"]["revision"] = "new"
        self.worker.review_fails = True
        self.until("investigation")
        self.assertIn("deadline", self.tracker.items["issue"]["projection"])
        calls = len(self.worker.calls)
        self.tracker.items["issue"]["revision"] = "third-input"
        self.assertEqual(self.scan()["outcomes"]["issue"]["next_action"],
                         "prior bounded correction exhausted")
        self.assertEqual(len(self.worker.calls), calls)

    def test_unauthorized_holds_and_project_isolation(self):
        self.checks.approved = False
        self.assertTrue(self.scan()["errors"])
        self.assertFalse(self.worker.calls or self.tracker.writes)
        self.checks.approved = True
        self.tracker.items["issue"]["held"] = True
        self.assertEqual(self.scan()["outcomes"]["issue"]["state"], "held")
        self.assertFalse(self.worker.calls or self.tracker.writes)
        config = {**self.config, "project": "other", "repository": "other-repo"}
        other = DeliveryLedger(self.root, "other")
        tracker, worker = Tracker(config), Worker(config)
        report = scan_once(config, other, tracker, worker, self.checks, lambda: self.now)
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(worker.calls), 1)
        self.assertEqual(worker.calls[0]["project"], "other")
        self.assertEqual([job["action"] for job, _ in self.ledger.rows()], ["policy-hold"])

    def test_foreign_provision_does_not_send_and_contended_work_recovers(self):
        worker_provision = self.worker.provision

        def crossed(job):
            result = worker_provision(job)
            return {**result, "binding": {**result["binding"], "project": "foreign"}}

        self.worker.provision = crossed
        second = deepcopy(self.tracker.items["issue"])
        second["id"] = "second"
        self.tracker.items["second"] = second
        self.worker.withhold = True
        self.scan()
        self.ledger = DeliveryLedger(self.root, "demo", existing=True)
        self.scan()
        self.assertEqual([job["action"] for job in self.worker.calls], ["provision"])
        self.worker.provision = worker_provision
        self.worker.withhold = False
        self.until("acceptance")
        for _ in range(20):
            if self.scan()["outcomes"]["second"]["state"] == "acceptance":
                break
        else:
            self.fail("independent second issue did not proceed")
        starts = [job for job in self.worker.calls if job["action"] == "provision"]
        self.assertEqual(len(starts), len({job["id"] for job in starts}))

    def test_refused_work_retires_then_remains_held_after_restart(self):
        original_send = self.worker.send

        def refuse(job, packet):
            result = original_send(job, packet)
            return {**result, "status": "refused"}

        self.worker.send = refuse
        for _ in range(4):
            self.scan()
        self.ledger = DeliveryLedger(self.root, "demo", existing=True)
        self.assertEqual(self.scan()["outcomes"]["issue"]["next_action"], "durable refusal")
        self.assertEqual([job["action"] for job in self.worker.calls], ["provision", "assess", "retire"])
        self.assertFalse(self.worker.bindings)
        self.tracker.items["issue"]["revision"] = "new-input"
        self.assertEqual(self.scan()["outcomes"]["issue"]["next_action"], "durable refusal")
        self.assertEqual([job["action"] for job in self.worker.calls], ["provision", "assess", "retire"])

    def test_same_project_concurrent_scan_has_no_effects(self):
        with self.ledger.scan_lock():
            report = self.scan()
        self.assertTrue(report["errors"])
        self.assertEqual(report["sent"], [])
        self.assertFalse(self.worker.calls or self.tracker.writes)

    def test_changed_observation_before_effect_keeps_journal_unsent(self):
        authorize = self.checks.authorize
        calls = 0

        def revoke(config, snapshot):
            nonlocal calls
            calls += 1
            result = authorize(config, snapshot)
            return {**result, "writer": calls == 1}

        self.checks.authorize = revoke
        report = self.scan()
        self.assertFalse(self.worker.calls or self.tracker.writes)
        self.assertEqual(report["sent"], [])
        self.assertTrue(report["held"])

    def test_recycled_session_cannot_send_and_changed_criteria_stay_frozen(self):
        self.scan()
        [binding] = self.worker.bindings.values()
        binding["session"] = "replacement"
        self.ledger = DeliveryLedger(self.root, "demo", existing=True)
        view = self.scan()["outcomes"]["issue"]
        self.assertEqual(view["next_action"], "provisioned binding missing, stale or reused")
        self.assertEqual([job["action"] for job in self.worker.calls], ["provision"])

        self.tracker.items["issue"]["expected"] = "weaker criterion"
        self.assertEqual(self.scan()["outcomes"]["issue"]["next_action"],
                         "changed approval, criterion or stale input")
        self.assertEqual([job["action"] for job in self.worker.calls], ["provision"])

    def test_stalled_ack_is_one_investigation_and_overdue_does_not_write(self):
        self.worker.broken = False
        self.worker.ack_phase = "assess"
        self.scan()
        self.assertEqual(self.scan()["outcomes"]["issue"]["state"], "active")
        self.worker.withhold = True
        self.worker.stalled = lambda job: job["action"] == "assess"
        view = self.scan()["outcomes"]["issue"]
        self.assertEqual(view["state"], "investigation")
        self.assertEqual(view["owner"], "coord")
        self.assertGreater(view["deadline"], view["next_check"])
        writes = len(self.tracker.writes)
        self.ledger = DeliveryLedger(self.root, "demo", existing=True)
        self.worker.stalled = lambda job: False
        self.now = view["next_check"]
        later = self.scan()
        self.assertEqual(later["overdue"], ["issue"])
        self.assertEqual(later["outcomes"]["issue"], view)
        self.assertEqual(len(self.tracker.writes), writes)
        self.assertEqual([job["action"] for job in self.worker.calls], ["provision", "assess"])
        self.assertEqual(sum(job["action"] == "investigation" for job, _ in self.ledger.rows()), 1)
        self.worker.withhold = False
        self.until("acceptance")
        self.assertEqual([job["action"] for job in self.worker.calls], ["provision", "assess", "retire"])

    def test_consumed_reply_is_checked_again_for_edits_removal_and_conflict(self):
        item = self.tracker.items["issue"]
        item["question"] = {"id": "question", "recommendation": "proceed", "tradeoff": "none",
                            "waiting": "wait"}
        reply = {"id": "reply", "author": "person", "verified": True, "question": "question",
                 "revision": "base", "decision": "proceed"}
        item["replies"] = [reply, {**reply, "id": "other"}]
        self.assertEqual(self.scan()["outcomes"]["issue"]["state"], "held")
        self.assertFalse(self.worker.calls)
        item["replies"] = [reply]
        self.scan()
        self.assertEqual([job["action"] for job in self.worker.calls], ["provision"])
        for invalid in ([{**reply, "edited": True}], [{**reply, "revision": "stale"}], [],
                        [reply, {**reply, "id": "conflicting"}]):
            with self.subTest(invalid=invalid):
                item["replies"] = invalid
                self.ledger = DeliveryLedger(self.root, "demo", existing=True)
                self.assertEqual(self.scan()["outcomes"]["issue"]["next_action"],
                                 "consumed reply missing, changed or conflicting")
                self.assertEqual([job["action"] for job in self.worker.calls], ["provision"])

    def test_lost_proof_retires_unused_lease(self):
        for _ in range(20):
            self.scan()
            if any(j["action"] == "provision" and j["packet"]["phase"] == "test" for j in self.worker.calls):
                break
        else:
            self.fail("missing test provision")
        self.checks.integrated = False
        self.tracker.items["other"] = dict(deepcopy(self.tracker.items["issue"]), id="other", projection=None)
        for i in range(20):
            if i == 3:
                self.ledger = DeliveryLedger(self.root, "demo", existing=True)
            self.assertEqual(self.scan()["outcomes"]["issue"]["state"], "held")
        self.assertTrue(any(j["outcome"] == "other" for j in self.worker.calls))
        self.assertFalse(any(j["action"] == "test" for j in self.worker.calls))
        self.assertFalse(self.worker.bindings)
        self.checks.integrated = True
        for _ in range(12):
            self.scan()
        self.assertEqual(sorted(j["outcome"] for j in self.worker.calls if j["action"] == "test"),
                         ["issue", "other"])

    def test_manifest_bound_during_provision_and_actual_test(self):
        self.config["require_manifest"] = True
        base = self.checks.integration
        marker = {"id": 1}
        seen = []

        def integration(config, outcome, candidate, review):
            seen.append(review)
            proof = base(config, outcome, candidate, review)
            manifest = {"head": candidate, "baseline": proof["baseline"], "frozen": proof["frozen"],
                        "review": dict(marker)}
            return {**proof, "manifest": manifest, "digest": sha256(
                json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode(),
            ).hexdigest()}

        self.checks.integration = integration
        for _ in range(16):
            self.scan()
            provisions = [job for job in self.worker.calls
                          if job["action"] == "provision" and job["packet"]["phase"] == "test"]
            if provisions:
                break
        [provision] = provisions
        self.assertTrue(seen and all(review["packet"]["binding"]["principal"] == "reviewer"
                                    and review["status"] == "pass" and review["native_id"]
                                    for review in seen))
        marker["id"] = 2
        self.assertEqual(self.scan()["outcomes"]["issue"]["state"], "held")
        self.assertFalse(any(job["action"] == "test" for job in self.worker.calls))
        self.assertFalse(self.worker.bindings)
        self.scan()
        self.assertFalse(self.worker.bindings)
        marker["id"] = 1
        self.until("acceptance")
        [test] = [job for job in self.worker.calls if job["action"] == "test"]
        self.assertEqual(test["packet"]["integration"], provision["packet"]["integration"])
        self.assertEqual(test["revision"], test["packet"]["integration"]["manifest"]["frozen"])

    def prepare_local(self, stalled=False):
        from ai_squad.v2.delivery import _key

        if stalled:
            self.worker.ack_phase = "repair"
            self.worker.stalled = lambda job: True
            self.worker.withhold = True
            self.until("investigation")
            self.worker.ack_phase = None
        else:
            for _ in range(12):
                self.scan()
                if any(j["action"] == "retire" and j["packet"]["phase"] == "repair"
                       for j in self.worker.calls):
                    break
        job, result = next((j, r) for j, r in self.ledger.rows() if j["action"] == "repair")
        self.config.update(max_repairs=2, local_rework={"issue": _key(job, result)})
        return job, result

    def test_only_retired_local_result_can_be_superseded(self):
        original = self.prepare_local()
        self.until("acceptance")
        self.assertIn(original, self.ledger.rows())
        repairs = [j for j in self.worker.calls if j["action"] == "repair"]
        self.assertEqual([j["packet"]["attempt"] for j in repairs], [1, 2])
        self.assertIn("fixed-1", repairs[1]["packet"]["exclude_revisions"])
        self.assertEqual([j["revision"] for j in self.worker.calls if j["action"] == "review"], ["fixed-2"])

    def test_review_rejection_after_local_rework_can_be_corrected_once(self):
        original = self.prepare_local()
        self.worker.review_fails = True
        self.until("investigation")
        previous = self.ledger.rows()
        self.assertIn(original, previous)
        self.assertFalse(any(j["action"] == "test" for j in self.worker.calls))
        self.config["max_repairs"] = 3
        self.worker.review_fails = False
        self.ledger = DeliveryLedger(self.root, "demo", existing=True)
        self.until("acceptance")
        self.scan()
        self.assertEqual(self.ledger.rows()[:len(previous)], previous)
        self.assertEqual([j["packet"]["attempt"] for j in self.worker.calls if j["action"] == "repair"],
                         [1, 2, 3])
        self.assertEqual([j["revision"] for j in self.worker.calls if j["action"] == "review"],
                         ["fixed-2", "fixed-3"])
        self.assertEqual([j["revision"] for j in self.worker.calls if j["action"] == "test"],
                         ["frozen-fixed-3"])

    def test_local_rework_stays_bounded(self):
        self.prepare_local()
        self.config["max_repairs"] = 3
        self.worker.review_fails = True
        self.until("investigation", 32)
        self.scan()
        self.config["max_repairs"] = 4
        self.assertEqual(self.scan()["outcomes"]["issue"]["next_action"], "reconcile local rework")
        self.assertEqual([j["packet"]["attempt"] for j in self.worker.calls if j["action"] == "repair"],
                         [1, 2, 3])
        self.assertFalse(any(j["action"] == "test" for j in self.worker.calls))

    def test_ack_requires_closed_mailbox_and_new_session(self):
        original = self.prepare_local(True)
        self.assertEqual(self.scan()["outcomes"]["issue"]["state"], "held")
        self.worker.bindings.clear()
        self.worker.closed_ack = lambda j, r: (j, r) == original
        self.until("acceptance")
        self.ledger = DeliveryLedger(self.root, "demo", existing=True)
        report = self.scan()
        from ai_squad.v2.delivery_service import _pending
        self.assertEqual(_pending(self.ledger.pending(), ()), {"issue"})
        self.assertEqual(_pending(self.ledger.pending(), report["excluded_repairs"]), set())
        self.assertEqual(_pending([dict(original[0], id="other")], report["excluded_repairs"]), {"issue"})
        self.assertIn(original, self.ledger.rows())
        repairs = [j for j in self.worker.calls if j["action"] == "repair"]
        self.assertEqual(len(repairs), 2)
        self.assertNotEqual(repairs[0]["packet"]["binding"], repairs[1]["packet"]["binding"])

    def test_lost_pin_after_provision_cannot_publish_discarded_tree(self):
        self.prepare_local()
        self.scan()
        self.assertEqual(self.worker.calls[-1]["action"], "provision")
        self.config.pop("local_rework")
        self.assertEqual(self.scan()["outcomes"]["issue"]["next_action"], "reconcile local rework")
        self.assertEqual(len([j for j in self.worker.calls if j["action"] == "repair"]), 1)

    def test_rework_never_replays_after_pin_or_hold_change(self):
        self.prepare_local()
        pin = self.config["local_rework"]["issue"]
        self.config["local_rework"]["issue"] = "a" * 64
        self.assertEqual(self.scan()["outcomes"]["issue"]["state"], "held")
        self.config["local_rework"]["issue"] = pin
        self.tracker.items["issue"]["held"] = True
        self.assertEqual(self.scan()["outcomes"]["issue"]["state"], "held")
        self.assertEqual(len([j for j in self.worker.calls if j["action"] == "repair"]), 1)

    def test_explicit_hold_is_retained_on_source_change(self):
        item = self.tracker.items["issue"]
        item["held"] = True
        self.scan()
        item.update(held=False, revision="replacement")
        self.ledger = DeliveryLedger(self.root, "demo", existing=True)
        self.assertEqual(self.scan()["outcomes"]["issue"]["state"], "held")
        self.assertFalse(self.worker.calls or self.tracker.writes)


if __name__ == "__main__":
    unittest.main()
