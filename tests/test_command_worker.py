"""Disposable repositories and scripted executables. No remote effects."""

from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from ai_squad.v2.command_worker import _checkout, _materialize, _settle, _turn
from ai_squad.v2.ephemeral import EphemeralWorker


_SCRIPT = """
import json, os, subprocess, sys
from pathlib import Path
job = json.loads(sys.stdin.readlines()[-1])
if kind == "codex":
    args = sys.argv[1:]
    sandbox = "workspace-write" if job["action"] == "repair" else "read-only"
    assert args[:9] == ["exec", "--json", "--ephemeral", "--ignore-user-config", "--cd",
                        str(Path.cwd()), "--sandbox", sandbox, "--output-schema"]
    assert args[10:] == ["-"]
    assert json.loads(Path(args[9]).read_text())["additionalProperties"] is False
    assert Path(os.environ["CODEX_HOME"]).is_dir()
else:
    assert sys.argv[1:] == ["run", "--json"]
def emit(tag, **fields):
    print(json.dumps(dict(type=tag, **fields)), flush=True)
emit("thread.started", thread_id="thread-123", principal="actor", id=job["id"])
emit("turn.started")
candidate = None
if job["action"] == "repair":
    Path("result").write_text("done")
    subprocess.run(["git", "add", "result"], check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], check=True)
    candidate = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
result = dict(id=job["id"], revision=job["revision"], status=verdict,
              evidence="fixture-evidence", candidate=candidate)
message = dict(type="agent_message", text=json.dumps(result))
if kind == "codex":
    emit("item.completed", item=dict(type="agent_message", phase="commentary", text="Checking."))
    message["phase"] = "final_answer"
emit("item.completed", item=message)
emit("turn.completed")
sys.exit(exit_status)
"""


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


class CommandWorker(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.provision = "a" * 64
        self.checkout = self.root / self.provision
        self.checkout.mkdir(mode=0o700)
        self.git("init", "-q")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "user.name", "fixture")
        self.git("remote", "add", "origin", "https://github.com/example/repo.git")
        self.git("commit", "--allow-empty", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.check_output(["/usr/bin/git", *args], text=True, cwd=self.checkout,
                                       env={"PATH": "/usr/bin", "HOME": str(self.root),
                                            "GIT_CONFIG_NOSYSTEM": "1"}).strip()

    def executable(self, name, source):
        path = self.root / name
        path.write_text(f"#!{sys.executable} -I\n" + source)
        path.chmod(0o700)
        return path

    def setup_worker(self, action="assess", kind="jsonl", verdict="pass", exit_status=0, offline=False):
        self.action = action
        if action != "repair":
            for path in [self.checkout, *self.checkout.rglob("*")]:
                path.chmod(0o500 if path.is_dir() else 0o400)
        native = self.executable("script", f"{kind=!r}\n{verdict=!r}\n{exit_status=!r}\n" + _SCRIPT)
        argv = [str(native)] + (["run", "--json"] if kind == "jsonl" else [])
        profile = dict(worker="alias", principal="actor", capabilities=[action])
        common = dict(project="demo", repository="example/repo", generation="grant")
        config = self.root / "config"
        cfg = dict(**profile, **common, argv=argv, kind=kind, sha256=digest(native),
                   sessions=str(self.root), checkouts=str(self.root), codex_home=str(self.root), timeout=4)
        if offline:
            (self.root / "copies").mkdir(mode=0o700)
            cfg.update(checkouts=str(self.root / "copies"), offline_source=str(self.checkout))
        self.settings = cfg
        config.write_text(json.dumps(cfg))
        config.chmod(0o600)
        wrapper = self.executable("wrapper", f"""
import sys
sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})
from ai_squad.v2.command_worker import main
main({str(config)!r}, {digest(config)!r})
""")
        profile.update(executable=str(wrapper), sha256=digest(wrapper))
        self.worker = EphemeralWorker(self.root / "state", dict(**common, profiles=[profile],
                                      capacity=1, timeout=6, lease_seconds=12))

    def job(self, action, binding=None):
        packet = dict(repository="example/repo", generation="grant", phase=self.action,
                      exclude=[], operation=action)
        if binding:
            packet.update(binding=binding)
        if action == "retire":
            packet["work"] = self.action
        return dict(project="demo", id=self.provision if action == "provision" else action,
                    revision=self.base, criterion="c", outcome="outcome", action=action,
                    worker="alias" if binding else "provisioner", packet=packet)

    def execute(self):
        proof = self.worker.provision(self.job("provision"))
        self.assertIsNotNone(proof)
        binding = proof["binding"]
        job = self.job(self.action, binding)
        result = self.worker.send(job, job["packet"])
        for _ in range(300):
            if self.worker.stalled(job) or result and result["status"] != "received":
                break
            time.sleep(0.01)
            result = self.worker.readback(job)
        if result and result["status"] != "received":
            retirement = self.job("retire", binding)
            reply = self.worker.retire(retirement)
            # A lost response must be reconciled from the original reservation.
            receipt = self.worker.readback(retirement)
            self.assertIsNotNone(receipt, "missing durable retirement receipt")
            self.assertEqual(receipt["status"], "pass")
            if reply is not None:
                self.assertEqual(reply, receipt)
        return result

    def test_codex_profile_executes_only_the_scripted_cli(self):
        self.setup_worker(kind="codex")
        receipt = self.execute()
        self.assertEqual(receipt["status"], "pass")
        output = self.root / "state" / receipt["lease"] / "stdout.jsonl"
        self.assertIn("thread-123", output.read_text())
        self.assertEqual(output.stat().st_mode & 0o077, 0)

    def test_codex_final_refusal_is_preserved_after_commentary(self):
        self.setup_worker(kind="codex", verdict="refused")
        self.assertEqual(self.execute()["status"], "refused")

    def test_codex_requires_exactly_one_explicit_final(self):
        commentary = dict(type="agent_message", phase="commentary", text='{"status":"pass"}')
        final = dict(commentary, phase="final_answer")
        cases = [
            [commentary], [dict(final, phase="other"), final], [final, final],
            [dict(type="agent_message", text="{}")], [final, commentary],
            [dict(final, refusal="denied")], [dict(final, text="null"), final],
        ]
        cfg = dict(kind="codex", sessions=str(self.root))
        request = dict(job=dict(id="test"), binding=dict(session="lease"))
        for index, messages in enumerate(cases):
            events = [dict(type="thread.started", thread_id=str(index)), dict(type="turn.started")]
            events.extend(dict(type="item.completed", item=item) for item in messages)
            events.append(dict(type="turn.completed"))
            with self.subTest(index=index), patch("ai_squad.v2.command_worker._emit"):
                with self.assertRaises(ValueError):
                    _turn(iter(events), cfg, request)

    def test_command_repair_matches_real_commit(self):
        self.setup_worker(action="repair")
        receipt = self.execute()
        self.assertEqual(receipt["status"], "pass")
        self.assertEqual(receipt["candidate"], self.git("rev-parse", "HEAD"))
        self.assertNotEqual(receipt["candidate"], self.base)

    def test_retirement_commit_survives_a_busy_read_and_lost_reply(self):
        self.setup_worker(action="repair")
        read = self.worker._read
        retire = self.worker.retire
        interrupted = []

        def busy_once(job):
            result, live = read(job)
            if job["action"] == "retire" and result and not interrupted:
                interrupted.append(result)
                raise sqlite3.OperationalError("database is locked")
            return result, live

        def lose_reply(job):
            reply = retire(job)
            self.assertEqual([reply], interrupted)
            return None

        with patch.object(self.worker, "_read", side_effect=busy_once), \
                patch.object(self.worker, "retire", side_effect=lose_reply) as sends:
            self.assertEqual(self.execute()["status"], "pass")
            sends.assert_called_once()

    def test_offline_repair_supplies_a_separate_read_only_checkout_for_review(self):
        self.setup_worker(action="repair", offline=True)
        receipt = self.execute()
        self.assertEqual(receipt["status"], "pass")
        self.assertEqual(self.base, self.git("rev-parse", "HEAD"))
        self.assertFalse((self.checkout / "result").exists())
        self.assertEqual(self.git("config", "user.name"), "fixture")
        repair = self.root / "copies" / self.provision
        author = self.git("-C", str(repair), "show", "-s", "--format=%cn <%ce>")
        self.assertEqual(author, f"Local repair worker <repair-{self.provision[:16]}@workers.invalid>")
        review = dict(self.job("provision"), id="b" * 64, revision=receipt["candidate"])
        review["packet"].update(phase="review", references=[])
        with self.assertRaises(ValueError):
            _materialize(self.settings, review, False)
        review["packet"]["references"] = [receipt["evidence"]]
        target = _materialize(self.settings, review, False)
        _checkout(target, "example/repo", receipt["candidate"], False)
        self.assertEqual((target / "result").read_text(), "done")
        self.assertTrue(all(p.stat().st_nlink == 1 for p in (target / ".git/objects").rglob("*")
                            if p.is_file()))
        self.addCleanup(self.make_writable, target)

    @staticmethod
    def make_writable(target):
        for path in [target, *target.rglob("*")]:
            if path.is_dir():
                path.chmod(0o700)

    def test_offline_checkout_rejects_hooks_before_materialization(self):
        self.setup_worker(action="repair", offline=True)
        hook = self.checkout / ".git/hooks/post-checkout"
        hook.write_text("exit 1")
        hook.chmod(0o700)
        self.assertIsNone(self.worker.provision(self.job("provision")))
        self.assertEqual(list((self.root / "copies").iterdir()), [])

    def test_refusal_is_preserved(self):
        self.setup_worker(verdict="refused")
        self.assertEqual(self.execute()["status"], "refused")

    def test_nonzero_exit_cannot_produce_terminal_success(self):
        self.setup_worker(exit_status=3)
        self.assertEqual(self.execute()["status"], "received")

    def test_foreign_checkout_is_not_started(self):
        self.git("remote", "set-url", "origin", "https://github.com/other/repo.git")
        self.setup_worker()
        self.assertIsNone(self.worker.provision(self.job("provision")))
        self.assertFalse(list(self.root.glob("state/*/stdout.jsonl")))

    def test_recycled_native_session_cannot_acknowledge(self):
        self.setup_worker()
        stamp = self.root / sha256(b"thread-123").hexdigest()
        stamp.write_text("prior")
        self.assertIsNone(self.execute())
        self.assertEqual(stamp.read_text(), "prior")

    def test_review_cannot_pass_with_free_text_as_evidence(self):
        self.setup_worker(action="review")
        self.assertEqual(self.execute()["status"], "received")

    def test_no_change_and_wrong_revision(self):
        self.setup_worker(action="repair")
        job = self.job("repair")
        result = dict(id=job["id"], revision=self.base, status="pass", evidence="claim", candidate=self.base)
        with self.assertRaises(ValueError):
            _settle(dict(job=job), self.checkout, result)
        self.assertIsNone(self.worker.provision(dict(self.job("provision"), revision="b" * 40)))
