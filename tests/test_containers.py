"""The same path with real containers and the real Claude Code program.

Only the model behind Claude Code is a stand-in, with a made-up key. Needs Docker,
the image from ops/claude.Dockerfile and python:3.12-slim; otherwise these are skipped.
"""

import dataclasses
import json
import shutil
import subprocess
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from squad.agents import Outcome, Task
from squad.agents.claude import Claude
from squad.config import Project
from squad.errors import Stopping, Unavailable
from squad.feed import Feed
from squad.sandbox import Docker
from tests.fake_model import FakeModel
from tests.fakes import git
from tests.test_engine import GOOD, Case

IMAGES = ("squad-claude", "python:3.12-slim")


def ready() -> bool:
    return bool(shutil.which("docker")) and not subprocess.run(
        ["docker", "image", "inspect", *IMAGES], capture_output=True).returncode


def images(docker) -> list[str]:
    return docker._docker("images", "--filter", f"reference={docker.mark}-*", "--format", "{{.Repository}}:{{.Tag}}").split()


def remove_images(docker) -> None:
    for image in images(docker):
        docker._docker("rmi", image)


@unittest.skipUnless(ready(), "needs Docker and its images")
class Containers(Case):
    def setUp(self):
        super().setUp()
        self.docker = self.squad("data")
        # Every test uses the same names on purpose: the groups run side by side, like squads on one server.
        self.project = Project("DEMO", "roy/demo", "python:3.12-slim", "python3 -m unittest -q")
        self.name = "DEMO-1"

    def squad(self, folder):
        docker = Docker(threading.Event(), self.folder / folder)
        self.addCleanup(remove_images, docker)
        return docker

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
        self.assertEqual(self.docker._docker("ps", "-aq", "--filter", f"name={self.docker.mark}").strip(), "")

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
            self.assertEqual(self.docker._docker("ps", "-aq", "--filter", f"name={self.docker.mark}").strip(), "")

    def test_two_squads_on_one_server_leave_each_other_alone(self):
        """Same project, same ticket number, different data folders."""
        mine, other = self.squad("mine"), self.squad("other")
        slow = dataclasses.replace(self.project, setup="sleep 2", test="sleep 3; echo finished")
        with ThreadPoolExecutor(2) as pool:
            def both(work):
                first = pool.submit(work, mine)
                time.sleep(1)
                return first.result, pool.submit(work, other).result
            built = [result() for result in both(lambda squad: squad.prepare(slow, "a" * 40, self.files()))]
            for result in both(lambda squad: squad.test(built[squad is other], slow, self.files(), self.name, 30)):
                self.assertEqual((result().code, result().output.strip()), (0, "finished"))
        for sha in "bcde":  # enough new commits for the other squad to throw its oldest images away
            other.prepare(self.project, sha * 40, self.files())
        self.assertEqual(images(mine), [built[0]])

    def test_a_restarted_squad_removes_its_own_leftover(self):
        left = self.docker.name("test", self.name)
        subprocess.run(["docker", "run", "-d", "--name", left, "python:3.12-slim", "sleep", "60"], check=True, capture_output=True)
        self.addCleanup(self.docker._docker, "rm", "-f", left)
        again = self.squad("data")
        done = again.test("python:3.12-slim", dataclasses.replace(self.project, test="echo finished"), self.files(), self.name, 30)
        self.assertEqual(done.output.strip(), "finished")
        self.assertEqual(self.docker._docker("ps", "-aq", "--filter", f"name={left}").strip(), "")

    def test_a_container_killed_from_outside_is_not_a_failed_test(self):
        def kill():
            name = self.docker.name("test", self.name)
            while not self.docker._docker("ps", "-q", "--filter", f"name={name}").strip():
                time.sleep(0.1)
            self.docker._docker("kill", name)
        threading.Thread(target=kill, daemon=True).start()
        with self.assertRaisesRegex(Unavailable, "exit code 137"):
            self.docker.test("python:3.12-slim", dataclasses.replace(self.project, test="sleep 20"), self.files(), self.name, 30)

    def test_a_stop_that_reaches_docker_first_is_still_a_stop(self):
        def both():
            name = self.docker.name("test", self.name)
            while not self.docker._docker("ps", "-q", "--filter", f"name={name}").strip():
                time.sleep(0.1)
            self.docker._docker("kill", name)
            time.sleep(0.2)
            self.docker.stop.set()
        threading.Thread(target=both, daemon=True).start()
        with self.assertRaises(Stopping):
            self.docker.test("python:3.12-slim", dataclasses.replace(self.project, test="sleep 20"), self.files(), self.name, 30)

    def test_a_killed_program_is_a_failed_test(self):
        done = self.check("python3 -c 'import os; os.kill(os.getpid(), 9)'", self.files())
        self.assertEqual(done.code, 1, done.output)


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
        self.sandbox = self.docker
        self.jira.label("DEMO-1")
        engine = self.engine(self.claude(model), projects={"DEMO": self.project})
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

    def test_a_reviewer_can_read_and_change_nothing(self):
        model = FakeModel("work", [("Read", {"file_path": "/work/calc.py"}), ("Write", {"file_path": "/work/new.py", "content": "x"}),
                                   ("StructuredOutput", {"verdict": "approve", "reasons": "Read it."})])
        folder = self.files(calc_py="x = 41\n")
        result = self.claude(model).run(Task(self.name, "Review it.", folder, 1.0, 60, review=True), threading.Event())
        self.assertEqual((result.outcome, result.approved, result.text), (Outcome.DONE, True, "Read it."))
        self.assertFalse({tool["name"] for tool in model.requests[0]["tools"]} & {"Edit", "Write", "Bash"})
        self.assertIn("x = 41", str(model.requests[-1]["messages"]))
        self.assertEqual([file.name for file in folder.iterdir()], ["calc.py"])

    def test_its_steps_show_while_it_works_without_file_contents_or_keys(self):
        class Calls(list):  # the second call waits until the first one has been seen
            seen = threading.Event()

            def __getitem__(self, n):
                return super().__getitem__(n) if not n or self.seen.wait(30) else None
        model = FakeModel("work", Calls([
            ("Read", {"file_path": "/work/calc.py"}), ("Read", {"file_path": "/etc/passwd"}),
            ("Write", {"file_path": "/work/new.py", "content": "agent-token-1234 SECRET"}), ("Grep", {"pattern": "agent-token-1234"}),
            ("StructuredOutput", {"status": "done", "summary": "Added it."})]))
        feed, folder = Feed(self.folder), self.files(calc_py="x = 41\n")
        live = feed.follow(lambda: ["agent-token-1234"], run=1)

        def watch():
            while not (feed.path.exists() and "calc.py" in feed.path.read_text()):
                time.sleep(0.05)
            Calls.seen.set()
        threading.Thread(target=watch, daemon=True).start()
        result = self.claude(model).run(Task(self.name, "Do it.", folder, 2.0, 60, live=live), threading.Event())
        live.end("done", result.text)
        self.assertTrue(Calls.seen.is_set())
        self.assertIs(result.outcome, Outcome.DONE, result.text)
        shown = [(entry["kind"], entry.get("text")) for entry in map(json.loads, feed.path.read_text().split("\n")[1:-1])]
        self.assertEqual(shown, [("start", None), ("reads", "calc.py"), ("reads", "/etc/passwd"), ("gets", "an error from that step"),
                                 ("writes", "new.py"), ("searches for", "[key]"), ("end", "Added it.")])

    def stop_in_the_middle(self, asked, end):
        """End Claude while it waits for its answer number asked + 1."""
        class Calls(list):
            def __getitem__(self, n):
                return super().__getitem__(n) if n < asked else time.sleep(20)
        model = FakeModel("work", Calls([("Glob", {"pattern": f"*{n}"}) for n in range(5)]))

        def stop():
            while len(model.requests) <= asked:
                time.sleep(0.05)
            end()
        threading.Thread(target=stop, daemon=True).start()
        started = time.monotonic()
        with self.assertRaises(Stopping) as stopped:
            self.ask(model, usd=5.0)
        self.assertLess(time.monotonic() - started, 25)
        self.assertEqual(self.docker._docker("ps", "-aq", "--filter", f"name={self.docker.mark}").strip(), "")
        return stopped.exception.cost_usd

    def test_a_stopped_claude_says_what_it_spent(self):
        # Each answer of the stand-in costs $0.105. The one that was cut off is counted as a tenth of the limit.
        self.assertAlmostEqual(self.stop_in_the_middle(2, self.docker.stop.set), 0.21 + 0.5)

    def test_a_claude_stopped_at_its_first_question(self):
        self.assertAlmostEqual(self.stop_in_the_middle(0, self.docker.stop.set), 0.5)

    def test_a_claude_that_cannot_answer_any_more_has_an_unknown_cost(self):
        def both():
            self.docker._docker("kill", self.docker.name("agent", self.name))
            self.docker.stop.set()
        self.assertIsNone(self.stop_in_the_middle(1, both))

    def test_a_watcher_that_fails_changes_nothing(self):
        def broken(piece):
            raise RuntimeError("odd")
        done = self.docker.run(self.docker.name("test", self.name), ["--rm"], ["python:3.12-slim", "seq", "50000"], 30, watch=broken)
        self.assertEqual((done.code, done.output.split()[-1]), (0, "50000"))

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
