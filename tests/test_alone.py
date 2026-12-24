"""Running for weeks with nobody watching: signs of life, alerts, a full disk, two copies."""

import dataclasses
import unittest
from unittest import mock

from squad.agents import Outcome
from squad.config import load
from squad.jira import plain
from tests.fakes import ROY, ScriptedAgent, ends, writes
from tests.test_engine import GOOD, Case


class Alone(Case):
    def setUp(self):
        super().setUp()
        self.jira.add("DEMO-9", "How the squad is doing", "")
        self.config = dataclasses.replace(self.config, jira=dataclasses.replace(self.config.jira, status_ticket="DEMO-9"))

    def said(self):
        return [plain(comment["body"]) for comment in self.jira.issues["DEMO-9"]["comments"]]

    def test_a_sign_of_life_every_hour_in_one_comment(self):
        self.jira.label("DEMO-1")
        engine = self.engine(ScriptedAgent("one", ends(Outcome.QUESTION, "Which?", cost=0.5)))
        engine.sign_of_life()
        self.assertIn("Running. It last looked for work on Jan 15, 08:00 UTC.", self.said()[0])
        self.go(engine)
        self.clock.forward(3000)
        engine.sign_of_life()
        self.assertIn("Jan 15, 08:00 UTC", self.said()[0], "not yet an hour")
        self.clock.forward(600)
        engine.sign_of_life()
        self.assertEqual(len(self.said()), 1)
        self.assertIn("Jan 15, 09:00 UTC", self.said()[0])
        self.assertIn("0 in work, 0 waiting for review, 1 waiting for an answer", self.said()[0])
        self.assertIn("$0.50 of at most $20.00", self.said()[0])
        engine.sign_of_life(running=False)
        self.assertIn("Switched off on Jan 15, 09:00 UTC", self.said()[0])
        engine.sign_of_life()
        self.assertIn("Running.", self.said()[0], "a restart shows at once")

    def test_jira_down_only_delays_the_sign_of_life(self):
        engine = self.engine(ScriptedAgent("one", writes(GOOD)))
        self.jira.fail("POST", "comment", 503)
        engine.sign_of_life()
        self.jira.failures = []
        engine.sign_of_life()
        self.assertEqual(len(self.said()), 1)

    def test_an_alert_is_a_new_comment_once_a_day(self):
        engine = self.engine(ScriptedAgent("one", writes(GOOD)))
        for _ in range(3):
            engine.alert("disk", "nearly full")
        self.assertEqual(self.said(), ["AI squad alert\nnearly full\n"])
        self.clock.forward(24 * 3600)
        engine.alert("disk", "still nearly full")
        self.assertEqual(len(self.said()), 2)

    def test_an_alert_that_did_not_arrive_goes_out_later(self):
        engine = self.engine(ScriptedAgent("one", writes(GOOD)))
        self.jira.fail("POST", "DEMO-9/comment", 503)
        engine.alert("disk", "nearly full")
        self.jira.failures = []
        engine.alert("disk", "nearly full")
        self.assertEqual(len(self.said()), 1)

    def test_a_nearly_full_disk_pauses_the_work_and_says_so(self):
        self.jira.label("DEMO-1")
        agent = ScriptedAgent("one", writes(GOOD))
        engine = self.engine(agent)
        with mock.patch("squad.engine.shutil.disk_usage", return_value=mock.Mock(free=1.2e9)):
            self.go(engine)
        self.assertEqual(agent.tasks, [])
        self.assertIn("only 1.2 GB of disk space is left", self.said()[0])
        self.go(engine)
        self.assertEqual(self.row(engine)["state"], "review")

    def test_the_status_ticket_is_never_worked_on(self):
        self.jira.label("DEMO-9")
        agent = ScriptedAgent("one", writes(GOOD))
        self.go(self.engine(agent))
        self.assertEqual(agent.tasks, [])

    def test_a_status_ticket_must_be_a_key(self):
        text = ('data = "/x"\n[jira]\nurl = "https://a.example"\nemail = "a"\ntoken_file = "a"\nallowed = ["%s"]\n'
                'status_ticket = "%s"\n[github]\n[agents]\nbuilders = ["claude"]\n[agents.claude]\n'
                '[projects.DEMO]\nrepo = "a/b"\nimage = "x"\ntest = "true"\n')
        file = self.folder / "s.toml"
        file.write_text(text % (ROY, "DEMO-9"))
        self.assertEqual(load(file).jira.status_ticket, "DEMO-9")
        file.write_text(text % (ROY, "https://a.example/browse/DEMO-9"))
        with self.assertRaisesRegex(ValueError, "must be a ticket key"):
            load(file)


del Case


if __name__ == "__main__":
    unittest.main()
