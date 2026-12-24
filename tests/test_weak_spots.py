"""One test for each weak spot an independent review found in the first version."""

import base64
import dataclasses
import json
import subprocess
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from squad.agents import Outcome
from squad.config import GitHub as GitHubSettings, Limits
from squad.errors import Unavailable
from squad.jira import plain
from tests.fakes import ROY, STRANGER, ScriptedAgent, ends, git, writes
from tests.test_engine import BAD, GOOD, Case


class WeakSpots(Case):
    def setUp(self):
        super().setUp()
        self.jira.label("DEMO-1")

    def alerts(self):
        """A place that receives alerts and answers like Slack: 200 with the bare word ok."""
        got = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"])))["text"])
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")
        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return got, f"http://127.0.0.1:{server.server_port}/secret-path"

    def test_a_dead_jira_key_is_noticed_and_alerts_once(self):
        got, url = self.alerts()
        self.jira.dead_key = True
        engine = self.engine(ScriptedAgent("one", writes(GOOD)), alert_url=url)
        self.go(engine, looks=30)
        self.assertEqual(len(got), 1)
        self.assertIn("looks at jira failed", got[0])
        self.jira.dead_key = False
        self.go(engine)
        self.assertEqual(self.row(engine)["state"], "review")

    def test_an_agent_container_that_never_started_costs_nothing(self):
        def down(task, cancel):
            raise Unavailable("the container could not start")
        engine = self.engine(ScriptedAgent("one", *[down] * 6, writes(GOOD)))
        for _ in range(8):
            self.go(engine)
            self.clock.forward(3600)
        self.assertEqual(self.row(engine)["state"], "review")
        self.assertEqual(engine.store.spent(self.row(engine))["usd"], 0.25)

    def test_one_odd_ticket_does_not_hold_up_the_others(self):
        self.jira.add("DEMO-0", "Odd", "text")
        self.jira.comment("DEMO-0", ROY, "x")["body"] = {"type": "date"}  # no attrs, which plain() doesn't expect
        self.jira.label("DEMO-0")
        self.jira.comment("DEMO-1", ROY, "anonymous")["author"] = None
        self.jira.issues["DEMO-1"]["comments"][0]["updateAuthor"] = None
        engine = self.engine(ScriptedAgent("one", writes(GOOD)))
        self.go(engine)
        self.assertEqual(self.row(engine)["state"], "review")
        self.assertIsNotNone(engine.store.note("alert:odd:DEMO-0"))

    def test_lost_access_while_publishing_keeps_the_finished_work(self):
        agent = ScriptedAgent("one", writes(GOOD))
        engine = self.engine(agent)
        for status in (404, 301, 403):
            self.github.failures = []
            self.github.fail("GET", "pulls", status)
            self.go(engine)
            self.clock.forward(3600)
            self.assertEqual(self.row(engine)["state"], "publish")
        self.github.failures = []
        self.go(engine)
        self.assertEqual((self.row(engine)["state"], len(agent.tasks)), ("review", 1))

    def test_an_answer_that_is_cut_off(self):
        self.github.fail("GET", "pulls", 200, "cut")
        engine = self.engine(ScriptedAgent("one", writes(GOOD)))
        self.go(engine)
        self.assertEqual(self.row(engine)["state"], "publish")
        self.github.failures = []
        self.clock.forward(61)
        self.go(engine)
        self.assertEqual(self.row(engine)["state"], "review")

    def test_a_planted_git_folder_runs_nothing(self):
        """A submodule folder with its own .git/config would make git run a command on the server."""
        head = git(self.github.bare, "rev-parse", "stage")
        seed = self.folder / "hub" / "seed"
        git(seed, "update-index", "--add", "--cacheinfo", f"160000,{head},lib")
        git(seed, "commit", "-qm", "submodule")
        git(seed, "push", "-q", str(self.github.bare), "stage")
        proof = self.folder / "proof"

        def plant(task, cancel):
            inside = task.folder / "lib" / ".git"
            for name in ("objects", "refs"):
                (inside / name).mkdir(parents=True)
            (inside / "HEAD").write_text(head + "\n")
            (inside / "config").write_text(f"[core]\n\trepositoryformatversion = 0\n\tfsmonitor = touch {proof}\n")
            return writes(GOOD)(task, cancel)
        engine = self.engine(ScriptedAgent("one", plant))
        self.go(engine)
        self.assertBlocked(engine, ".git folder")
        self.assertFalse(proof.exists())

    def test_a_key_in_the_summary_is_not_published(self):
        def leak(task, cancel):
            return dataclasses.replace(writes(GOOD)(task, cancel), text="the key is agent-token-1234")
        engine = self.engine(ScriptedAgent("one", leak))
        self.go(engine)
        self.assertBlocked(engine, "own keys")
        self.assertNotIn("agent-token-1234", self.report())

    def test_words_that_would_ping_people_or_close_issues(self):
        def loud(task, cancel):
            return dataclasses.replace(writes(GOOD)(task, cancel), text="Closes #5, cc @torvalds")
        self.go(self.engine(ScriptedAgent("one", loud)))
        for text in (git(self.github.bare, "log", "-1", "--format=%B", "squad/DEMO-1"), self.github.pulls[0]["body"]):
            self.assertIn("Closes", text)
            self.assertNotIn("#5", text)
            self.assertNotIn("@torvalds", text)

    def test_the_daily_limit_holds_with_four_workers(self):
        for number in range(2, 7):
            self.jira.add(f"DEMO-{number}", "More", "text")
            self.jira.label(f"DEMO-{number}")
        agent = ScriptedAgent("one", writes(GOOD, cost=2.0))
        engine = self.engine(agent, limits=Limits(usd_per_run=2, usd_per_day=5))
        engine.poll()

        def drain():
            while engine.work():
                pass
        threads = [threading.Thread(target=drain) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(agent.tasks), 2)

    def test_a_long_outage_slows_down_tells_someone_and_costs_the_ticket_no_time(self):
        def slow_failure(task, cancel):
            self.clock.forward(240)
            return ends(Outcome.OUTAGE)(task, cancel)
        agent = ScriptedAgent("one", slow_failure)
        engine = self.engine(agent)
        for _ in range(24 * 12):
            self.go(engine)
            self.clock.forward(300)
        self.assertLess(len(agent.tasks), 35)
        self.assertIsNotNone(engine.store.note("alert:outage:one"))
        self.assertIn("Waiting", self.report())
        agent.moves = [writes(GOOD)]
        self.clock.forward(3600)
        self.go(engine)
        self.assertEqual(self.row(engine)["state"], "review")

    def test_a_refused_label_is_explained(self):
        got, url = self.alerts()
        self.jira.add("DEMO-7", "Theirs", "text")
        self.jira.label("DEMO-7", by=STRANGER)
        self.go(self.engine(ScriptedAgent("one", writes(GOOD)), alert_url=url), looks=5)
        self.assertEqual([text for text in got if "DEMO-7" in text],
                         ["AI squad: DEMO-7 was not started: the label was added by someone who isn't on the allowed list"])

    def test_deleting_a_link_keeps_the_file_it_points_to(self):
        seed = self.folder / "hub" / "seed"
        (seed / "latest.py").symlink_to("calc.py")
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "link")
        git(seed, "push", "-q", str(self.github.bare), "stage")
        self.go(self.engine(ScriptedAgent("one", writes(GOOD, delete=("latest.py",)))))
        changed = git(self.github.bare, "diff", "--name-status", "stage", "squad/DEMO-1").split()
        self.assertEqual(changed, ["D", "latest.py", "A", "sub.py", "A", "test_sub.py"])

    def test_files_that_gitignore_leaves_out_are_named(self):
        seed = self.folder / "hub" / "seed"
        (seed / ".gitignore").write_text(".env*\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "ignore")
        git(seed, "push", "-q", str(self.github.bare), "stage")
        self.go(self.engine(ScriptedAgent("one", writes(GOOD | {".env.example": "A=1\n"}))))
        self.assertIn("Left out because .gitignore excludes them: .env.example", self.report())

    def test_a_ticket_deleted_in_jira_is_given_up_after_a_while(self):
        def delete(task, cancel):
            del self.jira.issues["DEMO-1"]
            return writes(GOOD)(task, cancel)
        engine = self.engine(ScriptedAgent("one", delete))
        for _ in range(60):
            self.go(engine)
            self.clock.forward(1801)
        self.assertEqual((self.row(engine)["state"], self.row(engine)["untold"]), ("review", 0))

    def test_tickets_are_linked_to_the_site_people_open(self):
        """A Jira key with scopes works only at another address, which people can't open."""
        jira = dataclasses.replace(self.config.jira, site="https://people.example")
        self.go(self.engine(ScriptedAgent("one", writes(GOOD)), jira=jira))
        self.assertIn("(https://people.example/browse/DEMO-1)", self.github.pulls[0]["body"])

    def test_task_lists_keep_their_lines(self):
        items = [{"type": "taskItem", "content": [{"type": "text", "text": text}]} for text in ("Add login", "Log nothing")]
        self.assertEqual(plain({"type": "taskList", "content": items}), "- Add login\n- Log nothing\n")

    def test_signing_in_as_a_github_app(self):
        """The signature is checked with the public key, the way GitHub does it."""
        private, public = self.folder / "app.pem", self.folder / "app.pub"
        subprocess.run(["openssl", "genrsa", "-out", private, "2048"], check=True, capture_output=True)
        subprocess.run(["openssl", "rsa", "-in", private, "-pubout", "-out", public], check=True, capture_output=True)
        asked = []

        def app(request, path, body):
            text, _, signature = request.headers["Authorization"].removeprefix("Bearer ").rpartition(".")
            (self.folder / "sig").write_bytes(base64.urlsafe_b64decode(signature + "=="))
            subprocess.run(["openssl", "dgst", "-sha256", "-verify", public, "-signature", self.folder / "sig"],
                           input=text.encode(), check=True, capture_output=True)
            claims = json.loads(base64.urlsafe_b64decode(text.split(".")[1] + "=="))
            self.assertEqual(claims["iss"], "77")
            self.assertLessEqual(claims["exp"] - claims["iat"], 600)
            if path.endswith("/installation"):
                return 200, {"id": 5}, "application/json"
            asked.append(json.loads(body))
            return 201, {"token": "github-token-1234"}, "application/json"
        self.github.app = app
        settings = GitHubSettings(app_id=77, app_key_file=str(private), api=self.github.url, git=self.github.url)
        engine = self.engine(ScriptedAgent("one", writes(GOOD)), github=settings)
        self.go(engine)
        self.assertEqual(self.row(engine)["state"], "review", self.row(engine)["reason"])
        self.assertEqual(asked, [{"repositories": ["demo"], "permissions": {"contents": "write", "pull_requests": "write"}}])


del Case


if __name__ == "__main__":
    unittest.main()
