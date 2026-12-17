"""Crash and liveness checks use real private stores and an independent process."""

from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from ai_squad.models import Refused
from ai_squad.v2 import Store, scan_once
from ai_squad.v2.broker import run_cycle
from ai_squad.v2.fixture import BookingHarness, Project, RecordedPlanner, initialize


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = initialize(self.root, "one", correct=True)["config"]

    def test_process_exit_after_worker_commit_and_independent_alert(self):
        # The parent scanner and worker disappear before receipt delivery.
        process = subprocess.run([sys.executable, "-c", """
import os, sys
from ai_squad.v2 import scan_once
from ai_squad.v2.fixture import BookingHarness, Project, RecordedPlanner
class Interrupted(BookingHarness):
    def send(self, reservation, packet):
        super().send(reservation, packet)
        os._exit(73)
p = Project(sys.argv[1])
scan_once(p.config, p.store, Interrupted(p.folder), RecordedPlanner(), p.tracker(), lambda: 100)
""", self.config], timeout=15)
        self.assertEqual(process.returncode, 73)
        p = Project(self.config)
        alert = p.store.watch(lambda: 161)
        self.assertEqual(alert["kind"], "scheduler_stalled")
        self.assertIsNone(Store(p.store.path, "one").watch(lambda: 162))
        pending, = [r for r in p.store.evidence("seat")["reservations"] if r["channel"] == "worker"]
        self.assertEqual(pending["state"], "sending")
        reservation = pending["reservation"]["id"]
        report = p.scan()
        self.assertIn(reservation, report["reconciled"])
        self.assertNotIn(reservation, report["sent"])
        self.assertTrue(report["outcomes"]["seat"]["verified"])
        self.assertEqual(report["model_calls"], 0)
        self.assertFalse(Project(self.config).scan()["sent"])

    def test_stalled_ack_moves_to_readback_and_late_result_advances_once(self):
        class Slow(BookingHarness):
            def send(self, job, packet):
                return dict(super().send(job, packet), status="received")

            def readback(self, job):
                return None

        p = Project(self.config)
        slow = Slow(p.folder)
        for tick, status in ((100, "active"), (161, "held"), (220, "held")):
            scan_once(p.config, p.store, slow, RecordedPlanner(), p.tracker(), lambda: tick)
            card = p.tracker().snapshot()["cards"]["seat"]
            self.assertEqual(card["status"], status)
            self.assertEqual(card["next_action"], "readback")
        self.assertTrue(p.scan()["outcomes"]["seat"]["verified"])
        self.assertEqual(p.scan()["sent"], [])
        work = [op for op in p.store.evidence("seat")["reservations"] if op["channel"] == "worker"]
        self.assertEqual(len(work), 1)

    def test_pause_blocks_repair_until_exact_owner_resume(self):
        p = Project(initialize(self.root / "repair", "repair")["config"])
        p.scan()
        tracker = p.tracker()
        revision = tracker.snapshot()["cards"]["seat"]["revision"]
        for verb in ("pause", "resume"):
            event = tracker.reply("seat", verb, author="owner", revision=revision,
                                  question=f"seat:pause:{revision}")
            self.assertTrue(event["verified"])
            report = p.scan()
            if verb == "pause":
                self.assertTrue(report["outcomes"]["seat"]["paused"])
                self.assertEqual(report["model_calls"], 0)
            else:
                self.assertEqual(report["outcomes"]["seat"]["criteria"]["seat-limit"], "review")

    def test_coordinator_refusal_does_not_starve_independent_project(self):
        class Blocked:
            calls = 0

            def propose(self, context, limit):
                self.calls += 1
                raise Refused("synthetic policy event")

        blocked = Blocked()
        projects = {"one": Project(self.config),
                    "two": Project(initialize(self.root / "peer", "two", correct=True)["config"])}

        def scan(key):
            p = projects[key]
            if key == "one":
                return scan_once(p.config, p.store, BookingHarness(p.folder), blocked,
                                 p.tracker(), lambda: 100)
            return p.scan()

        results = [run_cycle(self.root / "broker", list(projects), scan) for _ in range(3)]
        self.assertFalse(any(item["errors"] for item in results))
        self.assertEqual(sum(len(s["reports"].get("one", {}).get("held", [])) for s in results), 1)
        self.assertEqual(blocked.calls, 1)
        self.assertEqual(projects["one"].tracker().snapshot()["cards"]["seat"]["status"], "held")
        self.assertEqual(projects["two"].tracker().snapshot()["cards"]["seat"]["status"], "acceptance")
