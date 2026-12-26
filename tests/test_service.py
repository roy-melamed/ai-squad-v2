"""The service as its own process: started, stopped and killed the way a server does it."""

import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

from squad.jira import plain
from squad.sandbox import Docker
from squad.store import Store
from tests.fake_model import FakeModel
from tests.fakes import ROY
from tests.test_containers import ready, remove_images
from tests.test_engine import GOOD, Case

SETTINGS = """
data = "{folder}/data"
poll_seconds = 1
claim_seconds = 4
[jira]
url = "{jira}"
email = "bot@example.com"
token_file = "{folder}/jira.key"
allowed = ["{roy}"]
status_ticket = "DEMO-9"
[github]
token_file = "{folder}/github.key"
api = "{github}"
git = "{github}"
[agents]
builders = ["claude"]
[agents.claude]
pay_with = "plan"
key_file = "{folder}/agent.key"
docker_options = ["--network", "host", "-e", "ANTHROPIC_BASE_URL={model}"]
[projects.DEMO]
repo = "roy/demo"
image = "python:3.12-slim"
test = "python3 -m unittest -q"
"""


@unittest.skipUnless(ready(), "needs Docker and its images")
class Service(Case):
    def setUp(self):
        super().setUp()
        self.jira.add("DEMO-9", "How the squad is doing", "")
        calls = [*[("Write", {"file_path": f"/work/{name}", "content": text}) for name, text in GOOD.items()],
                 ("StructuredOutput", {"status": "done", "summary": "Added sub."})]
        self.model = FakeModel("hang", calls)
        self.addCleanup(self.model.close)
        self.addCleanup(remove_images, Docker(threading.Event(), self.folder / "data"))
        self.settings = self.folder / "squad.toml"
        self.settings.write_text(SETTINGS.format(folder=self.folder, jira=self.jira.url, github=self.github.url,
                                                 model=self.model.url, roy=ROY))

    def start(self, command="run"):
        process = subprocess.Popen([sys.executable, "-m", "squad", command, "--config", str(self.settings)],
                                   cwd=Path(__file__).parent.parent, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def until(self, true, what, seconds=45):
        end = time.monotonic() + seconds
        while not true():
            self.assertLess(time.monotonic(), end, f"waited too long for {what}")
            time.sleep(0.1)

    def test_killed_in_the_middle_then_stopped_and_still_delivered(self):
        first = self.start()
        time.sleep(2)
        self.jira.label("DEMO-1")  # the service is already running, and nobody touches its settings
        self.until(lambda: self.model.requests, "the agent to start")
        first.kill()  # no chance to clean up: the agent's container is left behind

        seen = len(self.model.requests)
        second = self.start()
        self.until(lambda: len(self.model.requests) > seen, "the restarted service to pick the ticket up again")
        second.send_signal(signal.SIGTERM)
        self.assertEqual(second.wait(20), 0, "a normal stop is clean")

        self.model.mode = "work"
        third = self.start()
        self.until(lambda: self.jira.issues["DEMO-1"]["labels"] == ["squad-review"], "the review")
        third.send_signal(signal.SIGTERM)
        third.wait(20)
        self.assertEqual(len(self.github.pulls), 1)
        self.assertIn("Ready for your review", self.report())
        self.assertIn("3 run(s), counting each unknown cost as its limit", self.report())

    def test_a_second_copy_is_refused_and_a_stop_that_reaches_everything_is_not_a_failed_run(self):
        self.jira.label("DEMO-1")
        first = self.start()
        self.until(lambda: self.model.requests, "the agent to start")
        second = self.start("once")
        self.assertEqual(second.wait(20), 1)
        self.assertIn("another squad is already working with", second.stdout.read())
        os.killpg(first.pid, signal.SIGTERM)  # like Ctrl-C: Docker's client gets it at the same moment
        self.assertEqual(first.wait(20), 0)
        self.assertIn("Switched off", plain(self.jira.issues["DEMO-9"]["comments"][0]["body"]))
        store = Store(self.folder / "data" / "squad.db")
        self.addCleanup(store._db.close)
        self.assertEqual([run["outcome"] for run in store._run("SELECT outcome FROM runs")], ["stopped"])

    def test_a_restart_removes_what_a_crash_left_running(self):
        self.settings.write_text(self.settings.read_text().replace("claim_seconds = 4", "claim_seconds = 120"))
        self.jira.label("DEMO-1")
        first = self.start()
        self.until(lambda: self.model.requests, "the agent to start")
        first.kill()
        first.wait()
        docker = Docker(threading.Event(), self.folder / "data")
        self.assertTrue(docker._docker("ps", "-q", "--filter", f"name={docker.mark}").strip())
        self.start("once").wait(30)  # the ticket is still claimed, so nothing new starts
        self.assertEqual(docker._docker("ps", "-aq", "--filter", f"name={docker.mark}").strip(), "")

    def test_check_health_and_status(self):
        check = self.start("check")
        self.assertEqual(check.wait(30), 0)
        out = check.stdout.read()
        self.assertEqual((out.count("ok "), out.count("UNSURE ")), (8, 1), out)  # the made-up agent key has an odd form
        self.assertEqual(self.jira.issues["DEMO-1"]["comments"], [])
        self.assertEqual(self.start("health").wait(10), 1, "nothing has looked at Jira yet")
        self.assertEqual(self.start("once").wait(30), 0)
        self.assertEqual(self.start("health").wait(10), 0)
        self.jira.fail("GET", "myself", 401)
        self.assertEqual(self.start("check").wait(30), 1)


del Case


if __name__ == "__main__":
    unittest.main()
