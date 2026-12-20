"""The scheduled scan, never the chat client, owns the investigation."""
import unittest
from unittest.mock import patch
import test_acceptance_coverage as coverage
from ai_squad.v2 import delivery_service as service
from ai_squad.v2.delivery import DeliveryLedger


class Investigation(unittest.TestCase):
    def setUp(self):
        self.original = case = coverage.Coverage()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.record(["simulation"])
        self.f = f = case.f
        f.checks.investigate = True
        f.checks.epic_children = {"issue": "epic"}

    def attempts(self):
        return [j for j in self.f.worker.calls if j["action"] == "investigate"]

    def test_scan_diagnoses_once_then_only_trusted_evidence_completes(self):
        f = self.f
        self.assertEqual(f.until("open", 1)["next_action"], "investigate")
        f.ledger = DeliveryLedger(f.root, "demo", existing=True)
        f.scan()
        job, = self.attempts()
        self.assertEqual(job["packet"]["gap"]["missing"], ["external response"])
        self.assertIn("tester", job["packet"]["exclude"])
        check = service._Checks.__new__(service._Checks)
        check.test_coverage = f.checks.test_coverage
        check.ledger = f.ledger
        check.binding = self.original.binding
        check.integration = f.checks.integration
        self.assertTrue(check.gap_current(job))
        for _ in range(7):
            f.scan()
        self.assertIn("external response", f.until("held", 1)["next_action"])
        self.assertFalse(f.worker.bindings)
        self.assertEqual(len(self.attempts()), 1)
        self.assertEqual(sum(j["action"] == "test" for j in f.worker.calls), 1)
        self.original.record(self.original.names)
        self.assertFalse(check.gap_current(job))
        f.until("verified", 1)

    def test_stale_lease_never_executes(self):
        for change in ("complete", "changed", "integration", "frozen", "evidence", "partial"):
            with self.subTest(change=change):
                case = Investigation()
                case.setUp()
                self.addCleanup(case.doCleanups)
                f = case.f
                f.scan()
                if change in ("frozen", "evidence"):
                    original = f.checks.integration
                    f.checks.integration = lambda *args: dict(original(*args), **{change: "other"})
                elif change == "partial":
                    case.original.record(["simulation"], value=b"different")
                elif change == "integration":
                    f.checks.integrated = False
                else:
                    case.original.record(case.original.names if change == "complete" else [])
                for _ in range(4):
                    f.scan()
                self.assertFalse(f.worker.bindings)
                self.assertFalse(case.attempts())

    def test_lost_ack_restart_and_hold_never_repeat(self):
        f = self.f
        f.scan()
        f.worker.ack_phase = "investigate"
        f.worker.withhold = True
        self.assertEqual(f.until("active", 1)["next_action"], "investigate")
        f.ledger = DeliveryLedger(f.root, "demo", existing=True)
        self.original.record(self.original.names)
        f.until("held", 1)
        for _ in range(4):
            f.scan()
        f.worker.withhold = False
        for _ in range(5):
            f.scan()
        self.assertFalse(f.worker.bindings)
        self.assertEqual(len(self.attempts()), 1)

    def test_hold_and_final_denial(self):
        f = self.f
        f.tracker.items["issue"]["held"] = True
        f.until("held", 1)
        self.assertFalse(f.worker.bindings)
        f.tracker.items["issue"]["held"] = False
        f.scan()
        with patch.object(f.worker, "send", side_effect=service.delivery.BeforeDispatchDenied):
            f.scan()
        for _ in range(4):
            f.scan()
        self.assertFalse(f.worker.bindings)
        self.assertFalse(self.attempts())
