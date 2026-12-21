"""Real local processes only, with no external services."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

from ai_squad.v2.ephemeral import EphemeralWorker


_SCRIPT = """
import json, os, sys, time
from pathlib import Path
assert os.getcwd() == os.environ["HOME"] == os.environ["TMPDIR"]
assert "CALLER_SECRET" not in os.environ
def log(value):
    with open("events", "a") as out:
        print(value, file=out)
log("start")
for line in sys.stdin:
    request = json.loads(line)
    job, binding = request["job"], request["binding"]
    action = job["action"]
    log(action)
    result = dict(job, status="pass", evidence="check/" + job["id"], native_id=request["native_id"])
    if action == "provision":
        result.update(binding=binding)
        if mode == "recycled":
            binding.update(session="old")
        if mode == "exit_setup":
            sys.exit(1)
        if mode == "silent":
            time.sleep(10)
    else:
        result.update(session=binding["session"], lease=binding["lease"])
        if action != "retire":
            if mode == "die":
                sys.exit(0)
            if mode == "closed":
                print(json.dumps(dict(result, status="received")), flush=True)
                sys.exit(1)
            if mode == "ack":
                print(json.dumps(dict(result, status="received")), flush=True)
                while not Path("continue").exists():
                    time.sleep(0.01)
            if mode == "refuse":
                result.update(status="refused")
            if mode == "stale":
                result.update(revision="old")
            if action == "repair":
                result.update(candidate="new-revision")
    print(json.dumps(result), flush=True)
    if action == "retire":
        sys.exit(0)
"""


class Leases(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = dict(project="one", repository="repo", generation="grant",
                           capacity=1, timeout=2, lease_seconds=6, profiles=[])

    def start(self, mode="ok"):
        path = self.root / "fixture"
        path.write_text(f"#!{sys.executable} -I\nmode={mode!r}\n" + _SCRIPT)
        path.chmod(0o700)
        self.config["profiles"] = [
            dict(worker=alias, principal=principal, capabilities=["assess", "repair"],
                 executable=str(path), sha256=sha256(path.read_bytes()).hexdigest())
            for alias, principal in (("a", "first"), ("b", "second"))
        ]
        self.worker = EphemeralWorker(self.root, self.config)

    def restart(self):
        self.worker = EphemeralWorker(self.root, self.config, existing=True)

    def job(self, action="provision", binding=None, phase="assess", key=None):
        packet = dict(repository="repo", generation="grant", phase=phase,
                      operation=action, exclude=["first"])
        if binding:
            packet["binding"] = binding
        return dict(project="one", id=key or action, action=action, packet=packet,
                    worker=binding["worker"] if binding else "provisioner",
                    outcome="1", criterion="test", revision="candidate")

    def events(self):
        return [p.read_text().splitlines() for p in self.root.glob("*/events")]

    def test_setup_exit_must_have_no_work_or_receipt(self):
        import sqlite3
        self.start("exit_setup")
        job = self.job()
        self.assertIsNone(self.worker.provision(job))
        self.restart()
        self.assertTrue(self.worker.closed_setup(job))
        self.assertFalse(self.worker.closed_setup(dict(job, revision="changed")))
        with sqlite3.connect(self.worker.path) as db:
            for field in ("ack", "terminal"):
                db.execute(f"UPDATE requests SET {field}='some response'")
                db.commit()
                self.assertFalse(self.worker.closed_setup(job))
                db.execute(f"UPDATE requests SET {field}=NULL")
            db.execute("INSERT INTO requests(id, lease, step) SELECT 'work',lease,1 FROM requests")
            db.commit()
            self.assertFalse(self.worker.closed_setup(job))

    def test_restart_after_ack_does_not_restart_or_resend(self):
        self.config.update(timeout=6, lease_seconds=20)
        self.start("ack")
        self.assertEqual(self.worker.discover("one", "repo"), [])
        # The caller exits while the worker is awaiting a result.
        code = """
from ai_squad.v2.ephemeral import EphemeralWorker
import json, os, sys
root, cfg, job, work = json.load(sys.stdin)
worker = EphemeralWorker(root, cfg, existing=True)
binding = worker.provision(job)["binding"]
work["worker"] = binding["worker"]
work["packet"]["binding"] = binding
print(json.dumps(worker.send(work, work["packet"])), flush=True)
os._exit(0)
"""
        args = [str(self.root), self.config, self.job(), self.job("assess")]
        child = subprocess.run([sys.executable, "-c", code], text=True, capture_output=True,
                               env=dict(os.environ, CALLER_SECRET="private"), input=json.dumps(args),
                               timeout=5, check=True)
        ack = json.loads(child.stdout)
        self.assertEqual(ack["status"], "received")
        self.restart()
        binding = self.worker.provision(self.job())["binding"]
        self.assertEqual(binding["principal"], "second")
        job = self.job("assess", binding)
        self.assertEqual(ack, self.worker.send(job, job["packet"]))
        self.assertFalse(self.worker.stalled(job))
        self.assertFalse(self.worker.closed_ack(job, ack))
        (self.root / binding["lease"] / "continue").touch()
        for _ in range(100):
            result = self.worker.readback(job)
            if result and result["status"] == "pass":
                break
            time.sleep(0.01)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["native_id"], ack["native_id"])
        self.assertEqual(result, self.worker.send(job, job["packet"]))
        retire = self.job("retire", binding)
        reply = self.worker.retire(retire)
        # The caller may lose a reply. Read the original reservation only.
        deadline = time.monotonic() + 6
        receipt = self.worker.readback(retire)
        while receipt is None and time.monotonic() < deadline:
            time.sleep(0.02)
            receipt = self.worker.readback(retire)
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt["status"], "pass")
        if reply is not None:
            self.assertEqual(reply, receipt)
        self.restart()
        self.assertEqual(receipt, self.worker.retire(retire))
        self.assertEqual(self.events(), [["start", "provision", "assess", "retire"]])

    def test_disappeared_worker_requires_exact_ack_and_closed_lease(self):
        self.start("closed")
        binding = self.worker.provision(self.job(phase="repair"))["binding"]
        job = self.job("repair", binding, "repair")
        ack = self.worker.send(job, job["packet"])
        self.assertEqual(ack["status"], "received")
        for _ in range(100):
            if self.worker.closed_ack(job, ack):
                break
            time.sleep(0.02)
        self.restart()
        self.assertTrue(self.worker.closed_ack(job, ack))
        self.assertFalse(self.worker.closed_ack(job, dict(ack, native_id="changed")))
        self.assertEqual(self.worker.readback(job), ack)

    def test_ack_requires_positive_exit_evidence(self):
        import sqlite3
        from unittest.mock import patch
        from ai_squad.v2 import ephemeral
        self.start("closed")
        binding = self.worker.provision(self.job(phase="repair"))["binding"]
        job = self.job("repair", binding, "repair")
        ack = self.worker.send(job, job["packet"])
        for _ in range(100):
            if self.worker.closed_ack(job, ack):
                break
            time.sleep(0.02)
        self.assertTrue(self.worker.closed_ack(job, ack))
        with patch.object(ephemeral, "_identity", side_effect=PermissionError):
            self.assertFalse(self.worker.closed_ack(job, ack))
        with sqlite3.connect(self.worker.path) as db:
            for identity in ("bad-identity", '[0,"0"]', '[1, "5"]', ephemeral._identity(os.getpid())):
                db.execute("UPDATE leases SET identity=?", (identity,))
                db.commit()
                self.assertFalse(self.worker.closed_ack(job, ack))

    def test_unused_expired_lease_has_exact_cancellation_receipt(self):
        self.config.update(timeout=1, lease_seconds=1.5)
        self.start()
        binding = self.worker.provision(self.job())["binding"]
        for _ in range(100):
            if self.worker.available("one", "repo", "assess", ["first"]):
                break
            time.sleep(0.04)
        self.restart()
        job = self.job("retire", binding)
        job["packet"]["work"] = "wrong"
        self.assertIsNone(self.worker.retire(job))
        job["packet"]["work"] = "provision"
        self.assertEqual(self.worker.retire(job)["status"], "pass")
        self.assertEqual(self.worker.readback(job)["evidence"], "unused lease closed")
        self.assertEqual(self.events(), [["start", "provision"]])

    def test_capacity_and_parallel_reservation(self):
        self.config.update(timeout=5, lease_seconds=15)
        self.start()
        available = lambda: self.worker.available("one", "repo", "assess", ["first"])
        self.assertTrue(available())
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(self.worker.provision, [self.job()] * 4))
        binding = self.worker.readback(self.job())["binding"]
        self.assertEqual(self.worker.discover("one", "repo"), [binding])
        self.assertEqual(self.worker.discover("two", "repo"), [])
        self.assertFalse(available())
        self.assertEqual(self.worker.provision(self.job(key="other"))["status"], "fail")
        self.assertEqual(self.events(), [["start", "provision"]])
        job = self.job("assess", binding)
        self.assertIsNone(self.worker.retire(self.job("retire", binding)))
        for invalid in (dict(binding, lease="old"), dict(binding, session="old"),
                        dict(binding, principal="first")):
            other = self.job("assess", invalid)
            self.assertIsNone(self.worker.send(other, other["packet"]))
        self.assertIsNone(self.worker.send(dict(job, revision="old"), job["packet"]))
        self.assertEqual(self.worker.send(job, job["packet"])["status"], "pass")
        self.assertIsNone(self.worker.send(dict(job, id="new"), job["packet"]))
        self.assertEqual(self.worker.retire(self.job("retire", binding))["status"], "pass")
        self.assertTrue(available())
        repair = self.worker.provision(self.job(phase="repair", key="next"))["binding"]
        self.assertNotEqual(repair["session"], binding["session"])
        job = self.job("repair", repair, phase="repair")
        self.assertEqual(self.worker.send(job, job["packet"])["candidate"], "new-revision")
        self.worker.retire(self.job("retire", repair, phase="repair", key="retire2"))

    def test_reject_changed_pins_aliases_and_foreign_jobs(self):
        self.start()
        self.assertIsNone(self.worker.provision(dict(self.job(), project="two")))
        self.assertFalse(self.worker.available("one", "other", "assess", []))
        self.assertFalse(self.worker.available("one", "repo", "review", []))
        self.assertFalse(self.worker.available("one", "repo", "assess", ["first", "second"]))
        with self.assertRaises(ValueError):
            EphemeralWorker(self.root, dict(self.config, generation="new"), existing=True)
        (self.root / "fixture").write_text("changed")
        self.assertFalse(self.worker.available("one", "repo", "assess", []))
        self.assertEqual(self.worker.provision(self.job())["status"], "fail")
        self.assertEqual(self.events(), [])

    def test_superseded_provision_can_only_be_retired_by_its_reservation(self):
        self.start()
        binding = self.worker.provision(self.job())["binding"]
        job = self.job("retire", binding)
        job["packet"]["work"] = "unrelated"
        self.assertIsNone(self.worker.retire(job))
        job["packet"]["work"] = self.job()["id"]
        self.assertEqual(self.worker.retire(job)["status"], "pass")
        self.assertEqual(self.events(), [["start", "provision", "retire"]])

    def test_refusal_is_durable(self):
        self.start("refuse")
        binding = self.worker.provision(self.job())["binding"]
        job = self.job("assess", binding)
        self.assertEqual(self.worker.send(job, job["packet"])["status"], "refused")
        self.restart()
        self.assertEqual(self.worker.send(job, job["packet"])["status"], "refused")
        self.worker.retire(self.job("retire", binding))
        self.assertEqual(self.events(), [["start", "provision", "assess", "retire"]])

    def test_stalled_worker_ack_does_not_establish_completion(self):
        self.config["timeout"] = 0.7
        self.start("ack")
        binding = self.worker.provision(self.job())["binding"]
        job = self.job("assess", binding)
        ack = self.worker.send(job, job["packet"])
        self.assertEqual(ack["status"], "received")
        for _ in range(100):
            if self.worker.available("one", "repo", "assess", []):
                break
            time.sleep(0.02)
        self.restart()
        self.assertTrue(self.worker.stalled(job))
        self.assertEqual(self.worker.readback(job), ack)
        self.assertEqual(self.worker.send(job, job["packet"]), ack)
        self.assertEqual(self.events(), [["start", "provision", "assess"]])

    def test_timeout_and_bad_identity_never_launch_twice(self):
        # Allow process startup on loaded runners. The silent fixture waits 10s.
        self.config["timeout"] = 3
        base = self.root
        for mode in ("silent", "recycled", "stale", "die"):
            with self.subTest(mode=mode):
                self.root = base / mode
                self.root.mkdir(mode=0o700)
                self.start(mode)
                receipt = self.worker.provision(self.job())
                if mode in ("silent", "recycled"):
                    self.assertIsNone(receipt)
                    expected = ["start", "provision"]
                else:
                    job = self.job("assess", receipt["binding"])
                    self.assertIsNone(self.worker.send(job, job["packet"]))
                    self.restart()
                    self.assertIsNone(self.worker.send(job, job["packet"]))
                    expected = ["start", "provision", "assess"]
                self.assertEqual(receipt, self.worker.provision(self.job()))
                self.assertEqual(self.events(), [expected])
                self.root = self.root.parent
