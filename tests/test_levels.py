"""Which model a ticket gets: a label says how hard the work is, the settings say which model that means."""

import unittest

from squad.agents.claude import Claude
from tests.fakes import ScriptedAgent, writes
from tests.test_engine import BAD, GOOD, Case


class Levels(Case):
    def levels(self, *labels, moves=(writes(GOOD),)):
        """Label the ticket, let the squad work, and return the level of each try."""
        for name in (*labels, "squad-ready"):
            self.jira.label("DEMO-1", name=name)
        agent = ScriptedAgent("one", *moves)
        engine = self.engine(agent)
        self.go(engine)
        self.assertEqual(self.row(engine)["state"], "review", self.row(engine)["reason"])
        return [task.level for task in agent.tasks]

    def test_without_a_label_it_is_standard(self):
        self.assertEqual(self.levels(), ["standard"])

    def test_a_label_chooses_and_stays_on_the_ticket(self):
        self.assertEqual(self.levels("squad-light"), ["light"])
        self.assertEqual(self.jira.issues["DEMO-1"]["labels"], ["squad-light", "squad-review"])

    def test_heavy_wins_over_light(self):
        self.assertEqual(self.levels("squad-light", "squad-heavy"), ["heavy"])

    def test_light_work_that_fails_its_tests_gets_the_standard_model(self):
        self.assertEqual(self.levels("squad-light", moves=(writes(BAD), writes(GOOD))), ["light", "standard"])

    def test_heavy_work_that_fails_its_tests_stays_heavy(self):
        self.assertEqual(self.levels("squad-heavy", moves=(writes(BAD), writes(GOOD))), ["heavy", "heavy"])

    def test_the_label_of_the_new_round_counts(self):
        agent = ScriptedAgent("one", writes(GOOD))
        engine = self.engine(agent)
        for labels in (["squad-light", "squad-ready"], ["squad-heavy", "squad-ready"]):
            self.jira.set_labels("DEMO-1", labels, self.config.jira.allowed[0])
            self.go(engine)
        self.assertEqual([task.level for task in agent.tasks], ["light", "heavy"])

    def test_each_ticket_of_an_epic_has_its_own(self):
        self.jira.add("DEMO-2", "The epic", "Two parts.", epic=True)
        self.jira.add("DEMO-3", "Second", "More.", parent="DEMO-2")
        self.jira.issues["DEMO-1"]["parent"] = {"key": "DEMO-2"}
        self.jira.issues["DEMO-1"]["labels"] = ["squad-light"]
        self.jira.issues["DEMO-3"]["labels"] = ["squad-heavy"]
        agent = ScriptedAgent("one", writes(GOOD), writes({"more.py": "x = 1\n"}))
        self.jira.label("DEMO-2")
        self.go(self.engine(agent), looks=4)
        self.assertEqual([task.level for task in agent.tasks], ["light", "heavy"])


class ClaudeModels(unittest.TestCase):
    def models(self, **settings):
        claude = Claude("claude", {"key_file": "unused", "pay_with": "plan"} | settings, None)
        chosen = {}
        for level in ("light", "standard", "heavy"):
            command = claude.command(1.0, level)
            chosen[level] = (command[command.index("--model") + 1],
                             command[command.index("--effort") + 1] if "--effort" in command else None)
        return chosen

    def test_defaults(self):
        self.assertEqual(self.models(), {"light": ("haiku", None), "standard": ("sonnet", None), "heavy": ("opus", None)})

    def test_settings(self):
        chosen = self.models(model="a", effort="low", light={"model": "b"}, heavy={"effort": "medium"})
        self.assertEqual(chosen, {"light": ("b", None), "standard": ("a", "low"), "heavy": ("opus", "medium")})
