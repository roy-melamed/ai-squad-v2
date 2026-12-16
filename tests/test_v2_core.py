from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from ai_squad.v2 import Store, make_config, scan_once, select


def receipt(reservation, status="pass", **extra):
    return {**reservation, "status": status, "native_id": reservation["id"],
            "evidence": "fixture://" + reservation["id"], **extra}


class Harness:
    def __init__(self):
        self.results = {}
        self.sends = []
        self.reads = []
        self.failed_check = False
        self.lose = False
        self.respond = True
        self.refuse = False

    def capabilities(self):
        return {"builder": ["check", "repair", "review", "retest"],
                "reviewer": ["review"], "verifier": ["retest"]}

    def send(self, reservation, packet):
        assert reservation["packet"] == packet
        self.sends.append(reservation)
        action = reservation["action"]
        status = "refused" if self.refuse else "fail" if self.failed_check and action == "check" else "pass"
        result = receipt(reservation, status)
        if action == "repair":
            result["candidate"] = "candidate-2"
        self.results[reservation["id"]] = result
        if self.lose:
            self.lose = False
            return None
        return result

    def readback(self, reservation):
        self.reads.append(reservation)
        return self.results.get(reservation["id"]) if self.respond else None


class Model:
    calls = 0

    def propose(self, context, limit):
        self.calls += 1
        return [{"id": gap["outcome"] + "/" + gap["criterion"], "outcome": gap["outcome"],
                 "criterion": gap["criterion"], "action": gap["action"], "cost": 0,
                 "information": "observe criterion", "stop": "one result"}
                for gap in context["gaps"]][:limit]


class Tracker:
    def __init__(self):
        self.events = []
        self.writes = []
        self.results = {}
        self.complete = True

    def capabilities(self):
        return ["board", "card"]

    def read(self, cursor):
        return {"events": deepcopy(self.events), "cursor": str(len(self.events)), "complete": self.complete}

    def apply(self, reservation, intent):
        self.writes.append(intent)
        result = receipt(reservation, observed=intent)
        self.results[reservation["id"]] = result
        return result

    def readback(self, reservation):
        return self.results.get(reservation["id"])


class CoreTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "core.db"
        self.config = make_config()
        self.store = Store(self.path, "demo")
        self.harness = Harness()
        self.model = Model()
        self.tracker = Tracker()
        self.now = 100

    def run_scan(self):
        self.now += 1
        return scan_once(self.config, self.store, self.harness, self.model, self.tracker, lambda: self.now)

    def second_outcome(self):
        second = deepcopy(self.config["outcomes"][0])
        second["id"] = "independent"
        second["criteria"][0]["scope"] = "other"
        self.config["outcomes"].append(second)

    def test_failed_check_repair_independent_review_retest_and_acceptance(self):
        self.config["board"] = {"columns": ["open", "accepted"]}
        self.config["automation_identity"] = "fixture-agent"
        self.harness.failed_check = True
        self.harness.lose = True
        first = self.run_scan()
        self.assertFalse(first["outcomes"]["seat"]["verified"])
        self.assertEqual(len(self.harness.sends), 1)
        self.store = Store(self.path, "demo")
        for _ in range(3):
            report = self.run_scan()
        self.assertTrue(report["outcomes"]["seat"]["verified"])
        self.assertEqual(report["outcomes"]["seat"]["revision"], "candidate-2")
        self.assertEqual([job["action"] for job in self.harness.sends],
                         ["check", "repair", "review", "retest"])
        self.assertEqual(len({job["worker"] for job in self.harness.sends[1:]}), 3)
        self.assertEqual(self.harness.reads, self.harness.sends[:1])
        question = report["outcomes"]["seat"]["question"]["id"]
        self.tracker.events.extend([
            dict(id="stale", project="demo", outcome="seat", revision="candidate-1",
                 kind="decision", author="owner", verified=True, question=question, decision="accept"),
            dict(id="valid", project="demo", outcome="seat", revision="candidate-2",
                 kind="decision", author="owner", verified=True, question=question, decision="accept"),
        ])
        accepted = self.run_scan()
        self.assertTrue(accepted["outcomes"]["seat"]["accepted"])
        self.assertIn("unverified decision: stale", accepted["errors"])
        self.assertEqual(self.tracker.writes[-1]["status"], "accepted")
        writes = len(self.tracker.writes)
        self.assertEqual(self.run_scan()["model_calls"], 0)
        self.assertEqual(len(self.tracker.writes), writes)
        self.assertEqual(sum(intent["kind"] == "board" for intent in self.tracker.writes), 1)
        self.assertEqual(self.store.replay(first["scan_id"]), first["selection"])
        self.assertEqual(len(self.store.evidence("seat")["decisions"]), 1)

    def test_model_refusal_is_not_replayed_on_restart(self):
        from ai_squad.models import Refused
        self.second_outcome()
        propose = self.model.propose
        attempts = []

        def respond(context, limit):
            if context["gaps"][0]["outcome"] == "independent":
                attempts.append(1)
                raise Refused("recorded refusal")
            return propose(context, limit)

        self.model.propose = respond
        first = self.run_scan()
        self.assertEqual(len(first["held"]), 1)
        self.store = Store(self.path, "demo")
        second = self.run_scan()
        self.assertEqual(attempts, [1])
        self.assertEqual(second["model_calls"], 0)
        self.assertEqual(second["held"], [])
        self.assertTrue(second["outcomes"]["seat"]["verified"])

    def test_conforming_outcome_and_watchdog(self):
        first = self.run_scan()
        self.assertTrue(first["outcomes"]["seat"]["verified"])
        self.assertEqual([job["action"] for job in self.harness.sends], ["check"])
        self.assertIsNone(self.store.watch(lambda: self.now + 60))
        self.assertEqual(self.store.watch(lambda: self.now + 61)["kind"], "scheduler_stalled")
        self.assertIsNone(Store(self.path, "demo").watch(lambda: self.now + 62))
        self.run_scan()
        self.assertIsNotNone(self.store.watch(lambda: self.now + 61))

    def test_uncertain_receipt_and_refusal_keep_independent_work_eligible(self):
        self.second_outcome()
        self.harness.refuse = True
        self.harness.lose = True
        self.run_scan()
        self.harness.refuse = False
        self.store = Store(self.path, "demo")
        report = self.run_scan()
        self.assertEqual(report["outcomes"]["independent"]["criteria"]["seat-limit"], "refused")
        self.assertTrue(report["outcomes"]["seat"]["verified"])
        self.assertEqual([job["outcome"] for job in self.harness.sends], ["independent", "seat"])
        self.assertEqual(self.run_scan()["model_calls"], 0)

    def test_incomplete_snapshot_and_approval_stop_effects(self):
        self.tracker.complete = False
        report = self.run_scan()
        self.assertIsNone(report["cursor"])
        self.assertFalse(self.harness.sends)
        self.assertFalse(self.tracker.writes)
        self.config["approval"]["revision"] = "old"
        with self.assertRaises(ValueError):
            self.run_scan()
        with self.assertRaises(ValueError):
            Store(self.path, "foreign")

    def test_revision_invalidates_pass_and_omits_stale_references(self):
        self.run_scan()
        self.tracker.events.append({
            "id": "rev", "project": "demo", "outcome": "seat", "kind": "revision",
            "revision": "new", "previous_revision": "candidate-1", "verified": True,
        })
        self.run_scan()
        self.assertEqual([job["revision"] for job in self.harness.sends], ["candidate-1", "new"])
        self.assertEqual(self.harness.sends[-1]["packet"]["references"], [])

    def test_concurrent_scan_cannot_claim_inflight_delivery(self):
        entered, released = Event(), Event()
        send = self.harness.send

        def wait_for_release(reservation, packet):
            entered.set()
            if not released.wait(5):
                raise TimeoutError("test sender not released")
            return send(reservation, packet)

        self.harness.send = wait_for_release
        with ThreadPoolExecutor() as executor:
            future = executor.submit(self.run_scan)
            try:
                self.assertTrue(entered.wait(5))
                other = Store(self.path, "demo")
                self.assertEqual(self.store.evidence("seat")["reservations"][0]["state"], "sending")
                blocked = scan_once(
                    self.config, other, self.harness, self.model, self.tracker, lambda: self.now,
                )
                self.assertIsNone(blocked["scan_id"])
                self.assertEqual(blocked["model_calls"], 0)
                self.assertEqual(other.watch(lambda: self.now + 61)["kind"], "scheduler_stalled")
            finally:
                released.set()
            self.assertTrue(future.result()["outcomes"]["seat"]["verified"])
        self.assertEqual(len(self.harness.sends), 1)

    def test_wrong_receipt_and_missing_required_proof_cannot_settle(self):
        self.config["outcomes"][0]["criteria"][0]["gates"] = ["checks", "protected-integration"]
        first = self.run_scan()
        [job] = self.harness.sends
        self.assertEqual(first["held"], [job["id"]])
        self.harness.results[job["id"]] = receipt(job, project="other", proofs={
            "checks": "fixture://checks", "protected-integration": "fixture://integration",
        })
        self.assertFalse(self.run_scan()["outcomes"]["seat"]["verified"])
        self.harness.results[job["id"]] = receipt(job, proofs={
            "checks": "fixture://checks", "protected-integration": "fixture://integration",
        })
        self.assertTrue(self.run_scan()["outcomes"]["seat"]["verified"])
        self.assertEqual(self.harness.sends, [job])

    def test_repeated_failure_creates_bounded_investigation(self):
        original_send = self.harness.send

        def fail_review(job, packet):
            result = original_send(job, packet)
            return {**result, "status": "fail"} if job["action"] == "review" else result

        self.harness.send = fail_review
        self.harness.failed_check = True
        for _ in range(3):
            self.run_scan()
        evidence = self.store.evidence("seat")["criteria"]["seat-limit"]
        self.assertEqual(evidence["next"], "investigation")
        self.assertEqual(evidence["investigation"]["owner"], "developer")
        self.assertEqual(evidence["investigation"]["deadline"], self.now + 3600)
        self.assertEqual(self.run_scan()["model_calls"], 0)
        self.assertEqual([job["action"] for job in self.harness.sends], ["check", "repair", "review"])

    def test_strict_selection_budget_dependencies_and_conflicts(self):
        gap = {"outcome": "o", "criterion": "c", "revision": "r", "action": "check",
               "scope": "one", "expected": "expected"}
        snapshot = {"gaps": [gap], "capabilities": {"worker": ["check"]}}
        proposal = {"id": "good", "outcome": "o", "criterion": "c", "action": "check",
                    "information": "uncertainty", "stop": "stop", "cost": 0}
        proposals = [
            proposal, {**proposal, "id": "conflict"}, {**proposal, "id": "cost", "cost": 2, "value": 3},
            {**proposal, "id": "dependent", "requires": ["missing"]},
            {**proposal, "id": "weak", "expected": "other"},
        ]
        policy = {"version": "1"}
        capacity = {"slots": 1, "budget": 0, "max_actions": 1}
        result = select(snapshot, proposals, policy, capacity)
        self.assertEqual(result, select(snapshot, list(reversed(proposals)), policy, capacity))
        self.assertEqual([item["proposal"] for item in result["selected"]], ["conflict"])
        self.assertEqual({item["id"] for item in result["deferred"]}, {"cost", "dependent", "good"})
        self.assertEqual(result["held"][0]["id"], "weak")


if __name__ == "__main__":
    unittest.main()
