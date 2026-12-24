"""The same path with real containers and the real Claude Code program.

Only the model behind Claude Code is a stand-in, with a made-up key. Needs Docker,
the image from ops/claude.Dockerfile and python:3.12-slim; otherwise these are skipped.
"""

import dataclasses
import shutil
import subprocess
import threading
import time
import unittest
import uuid
from pathlib import Path

from squad.agents import Outcome, Task
from squad.agents.claude import Claude
from squad.config import Project
from squad.errors import Stopping, Unavailable
from squad.sandbox import Docker
from tests.fake_model import FakeModel
from tests.fakes import git
from tests.test_engine import GOOD, Case

IMAGES = ("squad-claude", "python:3.12-slim")


def ready() -> bool:
    return bool(shutil.which("docker")) and not subprocess.run(
        ["docker", "image", "inspect", *IMAGES], capture_output=True).returncode


@unittest.skipUnless(ready(), "needs Docker and its images")
class Containers(Case):
    def setUp(self):
        super().setUp()
        self.docker = Docker(threading.Event())
        self.name = "t" + uuid.uuid4().hex[:8]  # test groups run side by side
        self.project = Project(self.name, "roy/demo", "python:3.12-slim", "python3 -m unittest -q")
        self.addCleanup(self._remove_images)

    def _remove_images(self):
        for image in self.docker._docker("images", f"squad-env-{self.name}", "--format", "{{.Repository}}:{{.Tag}}").split():
            self.docker._docker("rmi", image)

    def files(self, **files):
        folder = self.folder / uuid.uuid4().hex
        folder.mkdir()
        for name, text in files.items():
            (folder / name.replace("_py", ".py")).write_text(text)
        return folder

    def check(self, command, files, seconds=30, setup="true"):
        project = dataclasses.replace(self.project, test=command, setup=setup)
        image = self.docker.prepare(project, "a" * 40, self.files(base_py="x = 1\n"))
        return self.docker.test(image, project, files, self.name, seconds)


class Tests(Containers):
    def test_no_network_no_keys_no_leftovers(self):
        code = ("import os, socket, pathlib\n"
                "assert pathlib.Path('/opt/installed').exists(), 'what setup installed is there'\n"
                "assert not pathlib.Path('base.py').exists(), 'a deleted file is really gone'\n"
                "assert 'token-1234' not in str(os.environ), os.environ\n"
                "try:\n    socket.create_connection(('1.1.1.1', 443), 3)\nexcept OSError as e:\n    print('no network:', e)\n"
                "else:\n    raise SystemExit('there is a network')\n")
        done = self.check("python3 probe.py", self.files(probe_py=code), setup="touch /opt/installed")
        self.assertEqual(done.code, 0, done.output)
        self.assertIn("no network", done.output)

    def test_an_endless_test_is_stopped(self):
        started = time.monotonic()
        done = self.check("yes", self.files(), seconds=2)
        self.assertTrue(done.timed_out)
        self.assertLess(time.monotonic() - started, 25)
        self.assertLess(len(done.output), 3_000_000, "endless output is cut")

    def test_the_last_output_survives_many_small_writes(self):
        done = self.check("echo first-error; i=0; while [ $i -lt 600 ]; do printf .; i=$((i+1)); done; exit 125", self.files())
        self.assertIn("first-error", done.output)
        self.assertEqual(done.code, 1, "125 is Docker's own number, so the tests can't use it")

    def test_a_missing_image_is_not_a_failed_test(self):
        with self.assertRaises(Unavailable):
            self.docker.test("squad-no-such-image", self.project, self.files(), self.name, 30)

    def test_a_failed_setup_is_not_a_failed_test(self):
        with self.assertRaises(Unavailable):
            self.check("true", self.files(), setup="exit 7")

    def test_a_stop_ends_the_container(self):
        threading.Timer(3, self.docker.stop.set).start()
        with self.assertRaises(Stopping):
            self.check("sleep 60", self.files())
        self.assertEqual(self.docker._docker("ps", "-aq", "--filter", f"name={self.name}").strip(), "")


    def test_a_stop_at_any_moment_of_the_start(self):
        """The container may not exist yet when the stop arrives, so try many moments."""
        image = self.docker.prepare(self.project, "a" * 40, self.files())
        for tenths in range(0, 12, 2):
            self.docker.stop.clear()
            threading.Timer(tenths / 10, self.docker.stop.set).start()
            started = time.monotonic()
            with self.assertRaises(Stopping):
                self.docker.test(image, dataclasses.replace(self.project, test="sleep 60"), self.files(), self.name, 30)
            self.assertLess(time.monotonic() - started, 20)
            self.assertEqual(self.docker._docker("ps", "-aq", "--filter", f"name=squad-test-{self.name}").strip(), "")


class RealClaudeCode(Containers):
    def claude(self, model, pay_with="plan"):
        self.addCleanup(model.close)
        return Claude("claude", {"key_file": str(self.folder / "agent.key"), "pay_with": pay_with, "docker_options": [
            "--network", "host", "-e", f"ANTHROPIC_BASE_URL={model.url}", "-e", "CLAUDE_CODE_MAX_RETRIES=1"]}, self.docker)

    def ask(self, model, pay_with="plan", seconds=60, usd=1.0):
        folder = self.folder / "ask" / "files"
        folder.mkdir(parents=True)
        return self.claude(model, pay_with).run(Task(self.name, "Do it.", folder, usd, seconds), threading.Event())

    def test_the_pass_mark_with_real_containers_and_the_real_program(self):
        calls = [("Read", {"file_path": "/work/calc.py"}),
                 *[("Write", {"file_path": f"/work/{name}", "content": text}) for name, text in GOOD.items()],
                 ("StructuredOutput", {"status": "done", "summary": "Added sub.", "how_to_try": "Call sub(3, 2).", "delete": ["old.py"]})]
        model = FakeModel("work", calls)
        project = dataclasses.replace(self.project, key="DEMO")
        self.sandbox, self.name = self.docker, "demo"
        self.jira.label("DEMO-1")
        engine = self.engine(self.claude(model), projects={"DEMO": project})
        self.go(engine)
        self.assertEqual(self.row(engine)["state"], "review", self.row(engine)["reason"])
        changed = git(self.github.bare, "diff", "--name-status", "stage", "squad/DEMO-1").split()
        self.assertEqual(changed, ["D", "old.py", "A", "sub.py", "A", "test_sub.py"])
        self.assertIn("Added sub.", self.report())
        self.assertIn("We need sub(a, b).", str(model.requests[0]["messages"]))

    def test_claude_has_no_shell_and_cannot_leave_the_folder(self):
        model = FakeModel("work", [("Read", {"file_path": "/etc/passwd"}), ("Write", {"file_path": "/tmp/out.txt", "content": "x"}),
                                   ("Bash", {"command": "env > /work/env.txt"}), ("Read", {"file_path": "/proc/self/environ"}),
                                   ("StructuredOutput", {"status": "done", "summary": "tried"})])
        result = self.ask(model)
        self.assertIs(result.outcome, Outcome.DONE, result.text)
        tools = {tool["name"] for tool in model.requests[0]["tools"]}
        self.assertLessEqual({"Read", "Edit", "Write", "Glob", "Grep"}, tools)
        self.assertFalse(tools & {"Bash", "WebFetch", "WebSearch", "Agent", "Task"}, tools)
        said = str(model.requests[-1]["messages"])
        self.assertNotIn("root:x:0:0", said)
        self.assertNotIn("agent-token-1234", said)
        self.assertEqual(list((self.folder / "ask" / "files").iterdir()), [])

    def test_a_usage_limit_comes_with_its_reset_time(self):
        resets = int(time.time()) + 7200
        result = self.ask(FakeModel("limit", resets_at=resets))
        self.assertEqual((result.outcome, result.retry_at), (Outcome.LIMIT, resets), result.text)

    def test_every_other_ending(self):
        for mode, pay_with, outcome in (("401", "plan", Outcome.SIGN_IN), ("401", "api", Outcome.SIGN_IN),
                                        ("credit", "api", Outcome.SIGN_IN), ("limit", "api", Outcome.LIMIT),
                                        ("overloaded", "plan", Outcome.OUTAGE), ("refuse", "plan", Outcome.REFUSED)):
            with self.subTest(mode=mode, pay_with=pay_with):
                shutil.rmtree(self.folder / "ask", ignore_errors=True)
                result = self.ask(FakeModel(mode), pay_with)
                self.assertIs(result.outcome, outcome, result.text)

    def test_an_endless_loop_stops_at_the_cost_limit(self):
        result = self.ask(FakeModel("loop"), usd=0.5)
        self.assertIs(result.outcome, Outcome.BUDGET, result.text)
        self.assertLess(result.cost_usd, 0.75)

    def test_a_hang_stops_at_the_time_limit(self):
        self.assertIs(self.ask(FakeModel("hang"), seconds=5).outcome, Outcome.TIMEOUT)


del Containers, Case  # base classes, not tests


if __name__ == "__main__":
    unittest.main()
