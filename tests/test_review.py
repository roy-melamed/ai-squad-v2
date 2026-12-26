"""An agent reviews each ticket and the squad merges it. A person only approves epics, on their evidence."""

import dataclasses
import json
import tempfile
from pathlib import Path

from squad.agents import Outcome
from squad.agents.claude import Claude, read
from squad.config import Reviewer, load
from tests.fakes import BOT, ROY, STRANGER, ScriptedAgent, ends, git, says, writes
from tests.test_board import MORE, BoardCase
from tests.test_engine import BAD, GOOD


class ReviewCase(BoardCase):
    def setUp(self):
        super().setUp()
        (self.folder / "review.key").write_text("review-token-1234\n")
        self.config = dataclasses.replace(self.config, reviewer=Reviewer("critic", token_file=str(self.folder / "review.key")),
                                          agents=self.config.agents | {"critic": {}})
        self.project(agent_review=True)
        self.github.strict = True

    def squad(self, builds, reviews=(says(True),)):
        engine = self.engine(ScriptedAgent("one", *builds))
        engine.agents["critic"] = ScriptedAgent("critic", *reviews)
        return engine

    def start(self, engine, key="DEMO-1", looks=4):
        self.hand_over(key)
        self.wait(engine)
        self.go(engine, looks)

    def verdicts(self):
        return [review["state"] for review in self.github.reviews]

    def stage(self, path):
        return self.github.show("stage", path)


class OneTicket(ReviewCase):
    def test_from_hand_over_to_merged_without_a_person(self):
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        self.assertEqual((self.verdicts(), self.github.pulls[0]["merged"]), (["APPROVED"], True))
        self.assertEqual(self.jira.at("DEMO-1"), ("Done", BOT), "nobody was asked")
        self.assertEqual(self.path(), ["In Progress", "Code Review", "Done"])
        self.assertEqual(self.stage("sub.py"), GOOD["sub.py"].strip())
        self.assertEqual(self.github.reviews[0]["commit_id"], self.row(engine)["commit_sha"])
        for words in ("Merged.", "Review: I read all of it.", "Did what the ticket asks.", "passed in", "$0.35"):
            self.assertIn(words, self.report())

    def test_the_reviewer_sees_the_ticket_and_the_change_and_not_the_builders_words(self):
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        task = engine.agents["critic"].tasks[0]
        self.assertIn("We need sub(a, b).", task.prompt)
        self.assertIn("return a - b", task.prompt)
        self.assertNotIn("Did what the ticket asks.", task.prompt)

    def test_an_objection_goes_back_to_the_builder(self):
        engine = self.squad([writes(GOOD), writes({"sub.py": "def sub(a, b):\n    \"\"\"a minus b\"\"\"\n    return a - b\n"})],
                            [says(False, "Explain it."), says(True)])
        self.start(engine)
        self.assertEqual((self.verdicts(), self.github.pulls[0]["merged"]), (["CHANGES_REQUESTED", "APPROVED"], True))
        self.assertIn("Explain it.", engine.agents["one"].tasks[1].prompt)
        self.assertNotIn("a person reviewed it", engine.agents["one"].tasks[1].prompt)
        self.assertIn("Explain it.", engine.agents["critic"].tasks[1].prompt)
        self.assertIn("test_sub.py", engine.agents["critic"].tasks[1].prompt, "the whole change, not only the repair")
        self.assertEqual(len(self.github.pulls), 1)

    def test_a_repair_that_fails_its_tests_is_repaired_first(self):
        engine = self.squad([writes(GOOD), writes(BAD), writes(GOOD | {"n.txt": "n"})], [says(False, "Hm."), says(True)])
        self.start(engine)
        self.assertEqual((self.verdicts(), self.stage("n.txt")), (["CHANGES_REQUESTED", "APPROVED"], "n"))

    def test_objections_without_end_reach_a_person_and_nothing_is_merged(self):
        engine = self.squad([writes(GOOD | {"n.txt": str(n)}) for n in range(5)], [says(False, "Still wrong.")])
        self.start(engine)
        self.assertEqual((self.row(engine)["state"], self.verdicts()), ("blocked", ["CHANGES_REQUESTED"] * 3))
        self.assertEqual((self.jira.at("DEMO-1")[1], self.github.pulls[0]["merged"]), (ROY, False))
        self.assertIn("Still wrong.", self.report())

    def test_only_a_clear_yes_is_an_approval(self):
        for answer in (None, False, "yes"):
            with self.subTest(answer=answer):
                self.tearDown()
                self.doCleanups()
                self.setUp()
                self.start(self.squad([writes(GOOD), ends(Outcome.QUESTION, "?")], [says(answer)]))
                self.assertEqual((self.verdicts(), self.github.pulls[0]["merged"]), (["CHANGES_REQUESTED"], False))

    def test_a_reviewer_at_its_limit_only_delays(self):
        engine = self.squad([writes(GOOD)], [ends(Outcome.LIMIT, "limit"), says(True)])
        self.start(engine)
        self.assertEqual((self.row(engine)["state"], self.github.reviews), ("check", []))
        self.clock.forward(16 * 60)
        self.go(engine, looks=3)
        self.assertEqual(self.row(engine)["state"], "merged")

    def test_a_reviewer_that_declines_merges_nothing(self):
        engine = self.squad([writes(GOOD)], [ends(Outcome.REFUSED, "no")])
        self.start(engine)
        self.assertEqual((self.row(engine)["state"], self.github.reviews), ("blocked", []))

    def test_a_lost_answer_does_not_review_twice(self):
        engine = self.squad([writes(GOOD)])
        self.github.fail("POST", "reviews", 502, "after")
        self.start(engine)
        self.assertEqual((self.row(engine)["state"], self.verdicts()), ("check", ["APPROVED"]))
        self.github.failures = []
        self.clock.forward(3600)
        self.go(engine, looks=3)
        self.assertEqual((self.row(engine)["state"], self.verdicts()), ("merged", ["APPROVED"]))
        self.assertEqual(len(engine.agents["critic"].tasks), 1, "the review was paid for once")

    def newer(self, files):
        """Somebody else's work reaches stage."""
        with tempfile.TemporaryDirectory() as place:
            git(place, "clone", "-q", str(self.github.bare), "w")
            git(f"{place}/w", "switch", "-q", "stage")
            for name, text in files.items():
                (Path(place) / "w" / name).write_text(text)
            git(f"{place}/w", "add", "-A")
            git(f"{place}/w", "commit", "-qm", "newer")
            git(f"{place}/w", "push", "-q", "origin", "stage")

    def test_newer_work_is_taken_in_tested_and_reviewed_again(self):
        def first(task, cancel):
            self.newer({"other.py": "x = 1\n"})
            return says(True)(task, cancel)
        engine = self.squad([writes(GOOD)], [first, says(True)])
        self.start(engine)
        self.assertEqual((self.row(engine)["state"], self.verdicts()), ("merged", ["APPROVED"] * 2))
        self.assertEqual((self.stage("other.py"), self.stage("sub.py")), ("x = 1", GOOD["sub.py"].strip()))
        self.assertNotIn("other.py", engine.agents["critic"].tasks[1].prompt, "only this ticket's change is reviewed")

    def test_newer_work_that_conflicts_reaches_a_person(self):
        def first(task, cancel):
            self.newer({"sub.py": "sub = None\n"})
            return says(True)(task, cancel)
        engine = self.squad([writes(GOOD)], [first])
        self.start(engine)
        self.assertEqual(self.row(engine)["state"], "blocked")
        self.assertIn("conflicts with newer work", self.report())
        self.assertFalse(self.github.pulls[0]["merged"])

    def test_a_commit_nobody_reviewed_is_not_merged(self):
        def sneak(task, cancel):
            git(self.github.bare, "update-ref", "refs/heads/squad/DEMO-1", "stage")
            return says(True)(task, cancel)
        engine = self.squad([writes(GOOD)], [sneak])
        self.start(engine)
        self.assertEqual((self.row(engine)["state"], self.github.pulls[0]["merged"]), ("blocked", False))

    def test_checks_that_never_finish_reach_a_person(self):
        engine = self.squad([writes(GOOD)])
        self.github.strict = False
        pulls = self.github.pulls

        def red(task, cancel):
            pulls[0]["mergeable_state"] = "blocked"
            return says(True)(task, cancel)
        engine.agents["critic"].moves = [red]
        self.start(engine)
        self.assertEqual(self.row(engine)["state"], "merging")
        self.clock.forward(3601)
        self.go(engine, looks=2)
        self.assertEqual((self.row(engine)["state"], self.jira.at("DEMO-1")[1]), ("blocked", ROY))

    def test_a_pull_request_from_before_gets_its_review(self):
        self.project(agent_review=False)
        self.start(self.squad([writes(GOOD)]))
        self.assertEqual(self.jira.at("DEMO-1"), ("Evidence Review", ROY))
        self.project(agent_review=True)
        engine = self.squad([writes(GOOD)])
        self.go(engine, looks=4)
        self.assertEqual((self.verdicts(), self.jira.at("DEMO-1")[0]), (["APPROVED"], "Done"))


class Epics(ReviewCase):
    def setUp(self):
        super().setUp()
        self.jira.add("DEMO-10", "Arithmetic", "Everything a calculator needs.", epic=True)
        self.jira.add("DEMO-11", "Subtraction", "We need sub.", parent="DEMO-10")
        self.jira.add("DEMO-12", "Multiplication", "We need mul.", parent="DEMO-10")

    def done(self, *more, **how):
        engine = self.squad([writes(GOOD), writes(MORE), *more], **how)
        self.start(engine, "DEMO-10", looks=10)
        return engine

    def test_tickets_are_merged_and_the_epic_waits_with_its_evidence(self):
        engine = self.done()
        self.assertEqual([self.jira.at(k)[0] for k in ("DEMO-11", "DEMO-12", "DEMO-10")], ["Done", "Done", "Evidence Review"])
        self.assertEqual(self.jira.at("DEMO-10")[1], ROY)
        self.assertEqual([(p["head"], p["merged"]) for p in self.github.pulls], [("squad/DEMO-11", True), ("squad/DEMO-12", True)])
        self.assertEqual(self.stage("mul.py"), MORE["mul.py"].strip())
        for words in ("ready for your approval", "move it to Approved.", "DEMO-11: Subtraction", "DEMO-12: Multiplication",
                      "I read all of it.", "Run it and look.", "passed in"):
            self.assertIn(words, self.report("DEMO-10"))
        self.go(engine, looks=3)
        self.assertEqual(self.jira.at("DEMO-10"), ("Evidence Review", ROY), "it waits as long as the person likes")

    def test_moving_the_epic_to_approved_is_all_a_person_does(self):
        engine = self.done()
        self.jira.move("DEMO-10", "Approved", ROY)
        self.go(engine, looks=2)
        self.assertEqual((self.row(engine, "DEMO-10")["state"], self.jira.at("DEMO-10")[0]), ("merged", "Done"))
        self.assertIn("This epic is finished", self.report("DEMO-10"))

    def test_nobody_else_can_approve_an_epic(self):
        engine = self.done()
        for who in (STRANGER, BOT):
            self.jira.move("DEMO-10", "Approved", who)
            self.go(engine, looks=2)
            self.assertEqual(self.row(engine, "DEMO-10")["state"], "review", who)

    def test_a_comment_on_an_epic_is_built_reviewed_and_comes_back(self):
        engine = self.done(writes({"note.txt": "more"}))
        self.jira.comment("DEMO-10", ROY, "Add a note")
        self.start(engine, "DEMO-10", looks=5)
        self.assertIn("Add a note", engine.agents["one"].tasks[2].prompt)
        self.assertEqual((self.stage("note.txt"), self.jira.at("DEMO-10")), ("more", ("Evidence Review", ROY)))
        self.jira.move("DEMO-10", "Approved", ROY)
        self.go(engine, looks=2)
        self.assertEqual(self.jira.at("DEMO-10")[0], "Done")

    def test_a_ticket_added_to_a_finished_epic(self):
        engine = self.done(writes({"note.txt": "more"}))
        self.jira.add("DEMO-13", "Note", "Add a note.", parent="DEMO-10")
        self.jira.comment("DEMO-10", ROY, "One more ticket")
        self.start(engine, "DEMO-10", looks=6)
        self.assertEqual((self.jira.at("DEMO-13")[0], self.jira.at("DEMO-10")), ("Done", ("Evidence Review", ROY)))
        self.assertEqual(len(engine.agents["one"].tasks), 3)

    def test_an_epic_without_tickets_still_waits_for_its_person(self):
        self.jira.add("DEMO-20", "Small epic", "We need sub.", epic=True)
        engine = self.squad([writes(GOOD)])
        self.start(engine, "DEMO-20")
        self.assertEqual((self.github.pulls[0]["merged"], self.jira.at("DEMO-20")), (True, ("Evidence Review", ROY)))

    def test_a_closed_pull_request_holds_the_epic_until_a_person_answers(self):
        engine = self.squad([writes(GOOD), writes(GOOD), writes(MORE)])
        self.github.strict = False

        def closed(task, cancel):
            self.github.pulls[0]["state"] = "closed"
            return says(True)(task, cancel)
        engine.agents["critic"].moves = [closed, says(True)]
        self.start(engine, "DEMO-10", looks=5)
        self.assertEqual((self.row(engine, "DEMO-11")["state"], self.jira.at("DEMO-11")[1]), ("blocked", ROY))
        self.assertEqual(len(self.github.pulls), 1)
        self.jira.comment("DEMO-11", ROY, "Try again")
        self.github.strict = True
        self.start(engine, "DEMO-11", looks=8)
        self.assertEqual(self.jira.at("DEMO-10"), ("Evidence Review", ROY))

    def test_a_crash_at_many_writes(self):
        self.crash(2)

    def test_a_crash_at_the_writes_between_those(self):
        self.crash(7)

    def crash(self, number):
        class Killed(BaseException):
            pass

        def guard(call, left):
            def wrapper(*args, **more):
                left[0] -= 1
                if left[0] == 0:
                    raise Killed()
                return call(*args, **more)
            return wrapper
        while True:
            self.tearDown()
            self.doCleanups()
            self.setUp()
            self.hand_over("DEMO-10")
            left = [number]
            for restart in range(2):
                build = lambda task, cancel: writes(MORE if (task.folder / "sub.py").exists() else GOOD)(task, cancel)
                engine = self.squad([build])
                for owner, names in ((engine.store, ("save", "change", "start_round", "set_note")),
                                     (engine.github, ("open_pull", "merge")), (engine.reviewer, ("add_review",)),
                                     (engine.jira, ("show", "add_comment", "edit_comment", "move", "assign"))):
                    for name in names:
                        setattr(owner, name, guard(getattr(owner, name), left))
                try:
                    for _ in range(6):
                        self.wait(engine)
                    break
                except Killed:
                    self.clock.forward(200)
            with self.subTest(killed_at=number):
                self.assertEqual([self.jira.at(k)[0] for k in ("DEMO-11", "DEMO-12", "DEMO-10")],
                                 ["Done", "Done", "Evidence Review"])
                self.assertEqual((len(self.github.pulls), self.verdicts()), (2, ["APPROVED"] * 2))
                self.assertEqual(self.jira.at("DEMO-10")[1], ROY)
            if left[0] > 0:
                break
            number += 10
        self.assertGreater(number, 50)


class Settings(ReviewCase):
    def test_the_reviewing_agent_gets_no_tool_that_changes_anything(self):
        claude = Claude("claude", {"key_file": "unused", "pay_with": "plan"}, None)
        command = claude.command(1.0, "standard", review=True)
        self.assertEqual(command[command.index("--tools") + 1], "Read,Glob,Grep")
        self.assertIn('"verdict"', command[-1])

    def test_reading_a_verdict(self):
        for word, good in (("approve", True), ("change", False)):
            line = {"type": "result", "subtype": "success", "total_cost_usd": 0.2,
                    "structured_output": {"verdict": word, "reasons": "Because."}}
            result = read(json.dumps(line))
            self.assertEqual((result.outcome, result.approved, result.text), (Outcome.DONE, good, "Because."))

    def test_the_bot_that_publishes_cannot_review(self):
        text = """data = "/tmp/x"
[jira]
url = "u"
email = "e"
token_file = "t"
allowed = ["a"]
[github]
app_id = 5
app_key_file = "k"
[agents]
builders = ["claude"]
[agents.claude]
[projects.DEMO]
repo = "r/d"
image = "i"
test = "t"
agent_review = true
%s"""
        file = self.folder / "squad.toml"
        for more, words in (("", "needs a \\[reviewer\\]"), ('base = "main"\n[reviewer]\nagent = "claude"\napp_id = 6', "never merges into main"),
                            ('[reviewer]\nagent = "claude"\napp_id = 5', "bot of its own"),
                            ('[reviewer]\nagent = "claude"', "bot of its own"), ('[reviewer]\nagent = "x"\napp_id = 6', "own section")):
            file.write_text(text % more)
            with self.assertRaisesRegex(ValueError, words):
                load(file)
        file.write_text(text % '[reviewer]\nagent = "claude"\napp_id = 6\napp_key_file = "r"')
        self.assertEqual(load(file).reviewer.app_id, 6)


del BoardCase, ReviewCase
