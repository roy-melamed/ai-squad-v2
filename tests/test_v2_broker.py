from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from ai_squad.v2 import broker
from ai_squad.v2.broker import control, run_cycle


def active(project):
    return {"project": project, "sent": ["1"]}


class BrokerTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_persisted_rotation_deduplicates_and_handles_membership_change(self):
        projects = ["c", "a", "b", "a"]
        first = run_cycle(self.root, projects, active, capacity=2)
        self.assertEqual(first["order"], ["a", "b"])
        second = run_cycle(self.root, list(reversed(projects)), active, capacity=2)
        self.assertEqual(second["order"], ["c", "a"])
        self.assertEqual(second["next"], "b")
        changed = run_cycle(self.root, ["a", "c"], active)
        self.assertEqual(changed["order"], ["c"])
        self.assertEqual(run_cycle(self.root, projects, active, capacity=10)["order"], ["a", "b", "c"])
        self.assertEqual(run_cycle(self.root, projects, active, capacity=0)["order"], [])

    def test_holds_errors_and_mismatches_do_not_starve_healthy_projects(self):
        def scan(key):
            if key == "a":
                raise TimeoutError("private message")
            if key == "b":
                return {"project": key, "held": ["1"], "sent": []}
            if key == "c":
                return active("foreign")
            return active(key)

        keys = list("abcde")
        first = run_cycle(self.root, keys, scan)
        self.assertEqual(first["order"], list("abcd"))
        self.assertEqual(first["reports"]["b"]["held"], ["1"])
        self.assertEqual(first["errors"], {"a": "TimeoutError", "c": "ValueError"})
        self.assertEqual(run_cycle(self.root, keys, scan)["order"], ["e"])

    def test_interruption_releases_lock_and_preserves_next_turn(self):
        keys = ["a", "b"]

        def interrupted(key):
            self.assertTrue(run_cycle(self.root, keys, self.fail)["busy"])
            self.assertFalse(control(self.root, False))
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            run_cycle(self.root, keys, interrupted)
        self.assertEqual(run_cycle(self.root, keys, active)["order"], ["b"])

    def test_another_process_cannot_dispatch_or_reset_a_running_cycle(self):
        other = """import os, runpy, sys
api = runpy.run_path(sys.argv[1])
result = api['run_cycle'](sys.argv[2], ['a','b'], lambda key: os._exit(13))
assert result['busy'] and not api['control'](sys.argv[2], False)
"""
        def scan(project):
            child = subprocess.run([sys.executable, "-I", "-B", "-c", other,
                                    broker.__file__, self.root], timeout=5)
            return dict(active(project), exit=child.returncode)

        report = run_cycle(self.root, ["b", "a"], scan)
        self.assertEqual(report["reports"]["a"]["exit"], 0)
        self.assertEqual(run_cycle(self.root, ["a", "b"], active)["order"], ["b"])

    def test_rollback_stops_fixture_dispatch_and_preserves_receipts(self):
        keys = ["a", "b"]
        receipt = self.root / "receipt"
        receipt.write_text("held")
        run_cycle(self.root, keys, active)
        self.assertTrue(control(self.root, False))
        self.assertEqual(run_cycle(self.root, keys, self.fail)["order"], [])
        self.assertEqual(receipt.read_text(), "held")
        self.assertTrue(control(self.root, True))
        self.assertEqual(run_cycle(self.root, keys, active)["order"], ["b"])
