"""`squad check`: what it proves before the first ticket, and that proving it changes nothing."""

import contextlib
import io
import json
import unittest

from squad.__main__ import check
from squad.agents.claude import Claude
from tests.fakes import BOT, STRANGER, ScriptedAgent, writes
from tests.test_engine import GOOD, Case


class Check(Case):
    def check(self, key="sk-ant-oat01-made-up", pay_with="plan"):
        """Run the check with stand-ins. Returns its exit code and its lines."""
        file = self.folder / "claude.key"
        if key is not None:
            file.write_text(key)
        self.sandbox._docker = lambda *args, must=False: ""
        engine = self.engine(Claude("claude", {"key_file": str(file), "pay_with": pay_with}, self.sandbox))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = check(engine)
        return code, out.getvalue()

    def assertLine(self, start, words, out):
        lines = [line for line in out.splitlines() if words in line]
        self.assertEqual([line.split()[0] for line in lines], [start], out)

    def test_all_well_and_nothing_changed(self):
        before = json.dumps(self.jira.issues)
        code, out = self.check()
        self.assertEqual((code, out.count("ok  "), len(out.splitlines())), (0, 8, 9), out)
        self.assertIn("starts first: nothing", out)
        self.assertEqual(json.dumps(self.jira.issues), before)
        written = {path for method, path in self.jira.requests if method != "GET"}
        self.assertEqual(written, {"/rest/api/3/issue/DEMO-0" + end for end in ("", "/comment", "/transitions", "/assignee")},
                         "no real ticket is written to")

    def test_a_key_that_can_only_read(self):
        self.jira.read_only = True
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertLine("ok", "Jira search", out)
        self.assertLine("FAILED", "Jira writing DEMO", out)
        self.assertIn("scope does not match", out)
        self.assertIn("write:jira-work", out)

    def test_an_account_without_the_right_to_comment(self):
        self.jira.rights.remove("ADD_COMMENTS")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("lacks ADD_COMMENTS in DEMO", out)

    def test_a_board_without_the_statuses(self):
        self.jira.board = ["To Do", "In Progress", "In Review", "Done"]
        code, out = self.check()
        self.assertEqual(code, 0)
        self.assertLine("UNSURE", "board DEMO", out)
        self.assertIn("no status for approved (until then, you approve by merging the pull request)", out)

    def test_a_status_in_the_wrong_category(self):
        self.jira.categories = {"Evidence Review": "new", "Done": "indeterminate"}
        code, out = self.check()
        self.assertEqual(code, 0)
        self.assertLine("UNSURE", "board DEMO", out)
        self.assertIn("Evidence Review is in Jira's category To Do and belongs in In Progress", out)
        self.assertIn("Done is in Jira's category In Progress and belongs in Done", out)
        self.jira.categories = {"Approved": "done"}
        self.assertLine("ok", "board DEMO", self.check()[1])

    def test_it_names_what_would_start(self):
        self.jira.assign("DEMO-1", BOT)
        self.jira.add("DEMO-2", "Second", "text")
        self.jira.label("DEMO-2")
        self.jira.add("DEMO-3", "Theirs", "text", by=STRANGER, person=BOT)
        self.jira.add("DEMO-4", "Under way", "text", person=BOT)
        self.jira.move("DEMO-4", "In Progress")
        self.assertIn("starts first: DEMO-1, DEMO-2\n", self.check()[1])

    def test_what_jira_does_not_show_is_not_called_ok(self):
        self.jira.fail("GET", "mypermissions", 401)
        code, out = self.check()
        self.assertEqual(code, 0)
        self.assertLine("UNSURE", "Jira writing DEMO", out)

    def test_an_accepted_empty_write_proves_nothing(self):
        self.jira.fail("PUT", "DEMO-0", 200)
        self.assertLine("UNSURE", "Jira writing DEMO", self.check()[1])

    def test_jira_down_is_not_a_verdict(self):
        self.jira.fail("PUT", "DEMO-0", 503)
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("answered 503", out)
        self.assertNotIn("can't write", out)

    def test_the_agents_key_file(self):
        for key, pay_with, start, words in (
                (None, "plan", "FAILED", "can't read the key file"), ("", "plan", "FAILED", "one key and nothing else"),
                ("sk-ant-oat01-a sk-ant-oat01-b", "plan", "FAILED", "one key and nothing else"),
                ("sk-ant-api03-secret", "plan", "FAILED", "the other kind of key"),
                ("sk-ant-oat01-secret", "api", "FAILED", "the other kind of key"),
                ("something-secret", "plan", "UNSURE", "doesn't start with"), ("sk-ant-api03-secret\n", "api", "ok", "claude's key file")):
            with self.subTest(key=key, pay_with=pay_with):
                code, out = self.check(key, pay_with)
                self.assertEqual(code, int(start == "FAILED"), out)
                self.assertLine(start, "claude's key file", out)
                self.assertIn(words, out)
                self.assertNotIn("secret", out)

    def test_a_refused_write_says_why_in_the_log(self):
        self.jira.label("DEMO-1")
        self.jira.read_only = True
        engine = self.engine(ScriptedAgent("one", writes(GOOD)))
        self.go(engine)
        self.assertEqual((self.row(engine)["state"], self.row(engine)["misses"]), ("build", 1))
        said = self.log.getvalue()
        self.assertIn("answered 401: ", said)
        self.assertIn("scope does not match", said)
        self.assertIn("The Jira key probably can't write", said)
        self.jira.read_only = False
        self.clock.forward(61)
        self.go(engine)
        self.assertEqual(self.row(engine)["state"], "review")


del Case


if __name__ == "__main__":
    unittest.main()
