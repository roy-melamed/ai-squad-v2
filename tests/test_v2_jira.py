"""V2-06/07. Only local JSON requests and disposable SQLite files."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from ai_squad.v2.core import Store, make_config, scan_once
from ai_squad.v2.jira import JiraTracker, default_layout


QUESTION = {"id": "seat:scope", "recommendation": "Keep one seat",
            "tradeoff": "Fewer bookings", "waiting": "Allocation will wait"}


def card(**changes):
    return {"kind": "card", "outcome": "seat", "owner": "developer", "revision": "candidate-1",
            "status": "open", "last_result": "No verified result", "next_action": "check",
            "next_check": 120, "question": None, **changes}


def reserve(intent, key="r1"):
    return {"project": "demo", "id": key, "outcome": intent["outcome"], "action": "card",
            "revision": intent["revision"], "packet": intent}


class JiraTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "jira.sqlite"
        self.tracker = JiraTracker(self.path, "demo")

    def reopen(self, **kwargs):
        return JiraTracker(self.path, "demo", **kwargs)

    def project(self, **fields):
        self.assertIsNotNone(self.tracker.setup())
        intent = card(**fields)
        self.assertEqual(self.tracker.apply(reserve(intent), intent)["observed"], intent)
        return intent

    def answer(self, decision, **overrides):
        fields = {"author": "owner", "question": QUESTION["id"], "revision": "candidate-1"}
        return self.tracker.reply("seat", decision, **(fields | overrides))

    def test_board_verified_twice_and_concurrent_card_delivery(self):
        self.assertIsNone(self.tracker.snapshot()["board"])
        first = self.tracker.setup()
        second = self.reopen().setup()
        self.assertEqual(first, second)
        self.assertEqual(first["observed"]["layout"], default_layout())
        self.assertEqual(first["observed"]["automation_identity"], "automation")
        intent = card()
        with ThreadPoolExecutor(2) as pool:
            receipts = list(pool.map(lambda _: self.reopen().apply(reserve(intent), intent), range(2)))
        self.assertEqual(receipts[0], receipts[1])
        self.assertEqual(receipts[0]["observed"], intent)
        self.assertEqual(self.tracker.snapshot()["writes"], {"board": 1, "card": 1})
        self.assertEqual(self.tracker.snapshot()["cards"], {"seat": intent})

    def test_binding_permissions_and_automation(self):
        with self.assertRaises(ValueError):
            JiraTracker(self.path, "other")
        with self.assertRaises(ValueError):
            self.reopen(identity={"site": "another"})
        with self.assertRaises(ValueError):
            self.reopen(human="automation")
        self.assertIsNone(self.reopen(permissions=["card"]).setup())
        receipt = self.tracker.setup()
        changed = {**receipt["observed"], "automation_identity": "someone"}
        self.assertIsNone(self.tracker.apply({"id": "other", "project": "demo",
                                            "revision": "v1", "packet": changed}, changed))
        self.assertIsNone(self.reopen(permissions=["board"]).apply(reserve(card()), card()))
        self.assertEqual(self.tracker.snapshot()["writes"], {"board": 1, "card": 0})

    def test_configured_categories_and_transitions(self):
        layout = default_layout()
        layout["categories"].pop("open")
        with self.assertRaises(ValueError):
            self.reopen(layout=layout)
        layout = default_layout()
        layout["transitions"]["open"] = ["held"]
        self.tracker = self.reopen(layout=layout)
        self.project()
        for invalid in [card(status="active"), card(status="unknown"), card(owner=""),
                        card(next_check=True), card(question=QUESTION)]:
            self.assertIsNone(self.tracker.apply(reserve(invalid, "r2"), invalid))
        held = card(status="held")
        self.assertEqual(self.tracker.apply(reserve(held, "r2"), held)["observed"], held)
        self.assertEqual(self.tracker.snapshot()["writes"]["card"], 2)

    def test_loss_after_commit_requires_readback_no_resend(self):
        self.tracker.setup()
        service = self.tracker.service

        def lose(payload):
            response = service.request(payload)
            if json.loads(payload)["method"] == "apply":
                raise TimeoutError
            return response

        flaky = self.reopen(service=Mock(request=lose))
        job = reserve(card())
        self.assertIsNone(flaky.apply(job, card()))
        self.assertEqual(self.reopen().readback(job)["observed"], card())
        self.assertIsNone(self.tracker.readback({**job, "revision": "other"}))
        self.assertIsNone(self.tracker.apply(reserve(card(owner="other")), card(owner="other")))
        self.assertEqual(self.tracker.snapshot()["writes"]["card"], 1)
        self.tracker.status("seat", "held")
        self.assertIsNone(self.tracker.readback(job))

    def test_incomplete_cursor_and_missed_change_recovery(self):
        self.project()
        cursor = self.tracker.read()["cursor"]
        self.tracker.status("seat", "custom")
        self.assertIsNone(self.tracker.status("seat", "custom"))
        self.assertIsNone(self.tracker.apply(reserve(card(), "r2"), card()))
        service = self.tracker.service

        def truncate(payload):
            response = json.loads(service.request(payload))
            response["result"]["complete"] = False
            return json.dumps(response)

        partial = self.reopen(service=Mock(request=truncate))
        self.assertEqual(partial.read(cursor), {"cursor": cursor, "events": [], "complete": False})
        page = self.reopen().read(cursor)
        self.assertEqual([event["status"] for event in page["events"]], ["custom"])
        self.assertEqual(page, self.tracker.read(cursor))
        self.assertEqual(self.tracker.read(page["cursor"])["events"], [])

    def test_decision_identity_question_and_revision(self):
        self.project(owner="owner", question=QUESTION)
        for override in [{"author": "other"}, {"edited": True}, {"revision": "older"}, {"question": "old"}]:
            self.assertFalse(self.answer("proceed", **override)["verified"])
        for action in ("accept", "proceed?", "approve_prd", "spend", "deploy"):
            self.assertFalse(self.answer(action)["verified"])
        self.assertTrue(self.answer("pause")["verified"])
        self.assertFalse(self.answer("proceed")["verified"])
        self.assertTrue(self.answer("resume")["verified"])
        actual = self.answer("proceed", event_id="answer")
        self.assertTrue(actual["verified"])
        self.assertEqual(actual, self.answer("proceed", event_id="answer"))
        self.assertFalse(self.answer("proceed")["verified"])
        with self.assertRaises(ValueError):
            self.answer("pause", event_id="answer")

    def test_revision_invalidates_old_candidate(self):
        question = {**QUESTION, "id": "seat:accept:candidate-1"}
        original = self.project(owner="owner", status="acceptance", question=question,
                                last_result="fixture://pass")
        self.tracker.revision("seat", "candidate-2", "candidate-1")
        self.assertIsNone(self.tracker.readback(reserve(original)))
        self.assertFalse(self.answer("accept", question=question["id"])["verified"])
        self.assertIsNone(self.tracker.apply(reserve(card(), "r2"), card()))
        with self.assertRaises(ValueError):
            self.tracker.revision("seat", "candidate-1", "candidate-2")
        updated = card(revision="candidate-2")
        self.assertIsNotNone(self.tracker.apply(reserve(updated, "r3"), updated))
        self.assertEqual(self.tracker.snapshot()["cards"], {"seat": updated})

    def test_rejected_evidence_cannot_be_accepted(self):
        question = {**QUESTION, "id": "seat:accept:candidate-1"}
        self.project(owner="owner", status="acceptance", question=question, last_result="fixture://pass")
        self.assertTrue(self.answer("reject", question=question["id"])["verified"])
        self.assertFalse(self.answer("accept", question=question["id"])["verified"])
        forged = card(status="accepted")
        self.assertIsNone(self.tracker.apply(reserve(forged, "r2"), forged))

    def test_scans_require_receipt_and_verified_decision_on_tested_candidate(self):
        store = Store(self.path.with_name("ledger.sqlite"), "demo")
        cfg = make_config()
        cfg.update(board=default_layout(), automation_identity="automation")
        cfg["outcomes"][0]["question"] = QUESTION
        worker, model = Mock(), Mock()
        worker.capabilities.return_value = {"worker-a": ["check"]}
        model.propose.return_value = [
            dict(id="measure", outcome="seat", criterion="seat-limit", action="check",
                 information="Test concurrent booking", stop="One run", cost=0),
        ]
        worker.send.return_value = None
        worker.readback.side_effect = lambda job: {
            **job, "status": "received", "evidence": "fixture://check", "native_id": "check",
        }

        def scan():
            return scan_once(cfg, store, worker, model, self.reopen(), lambda: 100)

        def current():
            return self.tracker.snapshot()["cards"]["seat"]

        self.assertEqual(scan()["model_calls"], 0)
        self.assertEqual(current()["owner"], "owner")
        self.assertEqual(current()["question"], QUESTION)
        self.assertTrue(self.answer("proceed")["verified"])
        self.assertEqual(scan()["model_calls"], 1)
        self.assertEqual(current()["status"], "held")
        scan()
        self.assertEqual(current()["status"], "active")
        worker.readback.side_effect = lambda job: {
            **job, "status": "pass", "evidence": "fixture://check", "native_id": "check",
        }
        self.assertTrue(scan()["outcomes"]["seat"]["verified"])
        self.assertEqual(current()["status"], "acceptance")
        question = current()["question"]["id"]
        self.assertFalse(self.answer("accept", revision="older", question=question)["verified"])
        self.assertFalse(scan()["outcomes"]["seat"]["accepted"])
        self.assertTrue(self.answer("accept", question=question)["verified"])
        self.assertTrue(scan()["outcomes"]["seat"]["accepted"])
        self.assertEqual(current()["status"], "accepted")
        self.assertEqual(scan()["sent"], [])
        self.assertEqual(self.tracker.snapshot()["writes"]["board"], 1)
        model.propose.assert_called_once()
        worker.send.assert_called_once()

    def test_unknown_status_is_reported_once_and_known_state_recovers(self):
        cfg = make_config()
        cfg.update(board=default_layout(), automation_identity="automation")
        cfg["outcomes"][0]["question"] = QUESTION
        store = Store(self.path.with_name("ledger.sqlite"), "demo")

        def scan():
            return scan_once(cfg, store, Mock(), Mock(), self.reopen(), lambda: 10)

        scan()
        self.tracker.status("seat", "custom")
        self.assertEqual(scan()["unknown"], ["custom"])
        self.assertEqual(scan()["unknown"], [])
        self.assertEqual(self.tracker.snapshot()["cards"]["seat"]["status"], "custom")
        self.tracker.status("seat", "open")
        self.assertTrue(self.answer("pause")["verified"])
        self.assertTrue(scan()["outcomes"]["seat"]["paused"])
        self.assertEqual(self.tracker.snapshot()["cards"]["seat"]["status"], "held")
        self.assertTrue(self.answer("resume")["verified"])
        self.assertFalse(scan()["outcomes"]["seat"]["paused"])
        self.assertEqual(self.tracker.snapshot()["cards"]["seat"]["status"], "open")
