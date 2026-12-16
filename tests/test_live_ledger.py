from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from ai_squad.v2.live_ledger import Ledger


def job(**overrides):
    return {
        "id": "operation", "project": "project-a", "outcome": "issue",
        "criterion": "criterion", "revision": "revision", "worker": "worker",
        "action": "review", "packet": {"operation": "review", "inputs": [True]},
    } | overrides


def receipt(reservation, status="pass", **overrides):
    return {
        **reservation, "status": status, "native_id": "turn", "evidence": "fixture://evidence",
    } | overrides


class LiveLedgerTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.ledger = Ledger(self.root, "project-a")

    def reopen(self):
        return Ledger(self.root, "project-a")

    def test_restart_requires_readback_even_before_acknowledgment(self):
        reservation = job()
        self.assertTrue(self.ledger.reserve(reservation))
        ledger = self.reopen()
        self.assertEqual(ledger.rows(), [(reservation, None)])
        self.assertFalse(ledger.reserve(reservation))
        self.assertFalse(ledger.observe(reservation, None))
        self.assertEqual(ledger.pending(), [reservation])

        ack = receipt(reservation, "received")
        self.assertTrue(ledger.observe(reservation, ack))
        ledger = self.reopen()
        self.assertEqual(ledger.pending(), [reservation])
        self.assertEqual(ledger.rows(), [(reservation, ack)])
        self.assertFalse(ledger.reserve(reservation))

        completed = receipt(reservation)
        self.assertTrue(ledger.observe(reservation, completed))
        self.assertTrue(ledger.observe(reservation, completed))
        self.assertTrue(ledger.observe(reservation, ack))
        self.assertFalse(ledger.observe(reservation, receipt(reservation, "fail")))
        self.assertFalse(ledger.observe(reservation, receipt(reservation, evidence="different")))
        self.assertEqual(self.reopen().rows(), [(reservation, completed)])
        self.assertEqual(self.reopen().pending(), [])

    def test_concurrent_admission_has_one_winner(self):
        attempts = 8
        gate = Barrier(attempts, timeout=10)

        def reserve(index):
            ledger = self.reopen()
            candidate = job(worker=f"worker-{index}")
            gate.wait()
            return candidate, ledger.reserve(candidate)

        with ThreadPoolExecutor(max_workers=attempts) as executor:
            contenders = list(executor.map(reserve, range(attempts)))
        winners = [candidate for candidate, admitted in contenders if admitted]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.reopen().pending(), winners)

    def test_concurrent_conflicting_terminal_receipts_have_one_winner(self):
        reservation = job()
        self.assertTrue(self.ledger.reserve(reservation))
        gate = Barrier(2, timeout=10)

        def settle(status):
            ledger = self.reopen()
            evidence = receipt(reservation, status)
            gate.wait()
            return evidence, ledger.observe(reservation, evidence)

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(settle, ["pass", "refused"]))
        winners = [evidence for evidence, accepted in results if accepted]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.reopen().rows(), [(reservation, winners[0])])

    def test_all_echoes_and_native_identity_are_required(self):
        reservation = job()
        self.assertFalse(self.ledger.observe(reservation, receipt(reservation)))
        self.assertTrue(self.ledger.reserve(reservation))
        for field in reservation:
            with self.subTest(field=field):
                invalid = receipt(reservation)
                del invalid[field]
                self.assertFalse(self.ledger.observe(reservation, invalid))
        self.assertFalse(self.ledger.observe(
            reservation, receipt(reservation, packet={"operation": "review", "inputs": [1]}),
        ))
        for invalid in (
            receipt(reservation, evidence=" "), receipt(reservation, native_id=""),
            receipt(reservation, "unknown"), receipt(reservation, payload=float("nan")),
        ):
            self.assertFalse(self.ledger.observe(reservation, invalid))
        alternate = job(worker="wrong-worker")
        self.assertFalse(self.ledger.observe(alternate, receipt(alternate)))
        ack = receipt(reservation, "received")
        self.assertTrue(self.ledger.observe(reservation, ack))
        self.assertFalse(self.ledger.observe(reservation, receipt(reservation, native_id="another-turn")))
        self.assertFalse(self.ledger.observe(reservation, receipt(reservation, "received", evidence="changed")))
        self.assertEqual(self.reopen().rows(), [(reservation, ack)])

    def test_project_isolation_and_comment_refusal_are_durable(self):
        comment = job(action="comment", packet={"kind": "comment", "body": "fixture message"})
        other = job(project="project-b")
        second = Ledger(self.root, "project-b")
        self.assertFalse(self.ledger.reserve(other))
        self.assertFalse(second.reserve(comment))
        self.assertTrue(second.reserve(other))
        self.assertTrue(self.ledger.reserve(comment))
        refused = receipt(comment, "refused")
        self.assertTrue(self.ledger.observe(comment, refused))
        ledger = self.reopen()
        self.assertFalse(ledger.reserve(comment))
        self.assertFalse(ledger.observe(comment, receipt(comment, "received")))
        self.assertEqual(ledger.rows(), [(comment, refused)])
        self.assertEqual(ledger.pending(), [])
        self.assertEqual(second.rows(), [(other, None)])

    def test_invalid_jobs_and_lost_file_fail_closed(self):
        for invalid in (job(id=" "), job(extra=True), job(packet=[]), job(packet={"x": float("inf")})):
            self.assertFalse(self.ledger.reserve(invalid))
        self.ledger.path.unlink()
        with self.assertRaises(sqlite3.OperationalError):
            self.ledger.reserve(job())
        self.assertFalse(self.ledger.path.exists())


if __name__ == "__main__":
    unittest.main()
