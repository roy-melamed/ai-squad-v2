"""What a person approves goes to main and to production by itself, and nothing that they didn't approve goes along."""

from squad.config import Demo, load
from tests.fakes import BOT, ROY, git, nothing_to_show, says, tours, writes
from tests.test_board import MORE
from tests.test_engine import GOOD
from tests.test_review import ReviewCase


class Release(ReviewCase):
    def setUp(self):
        super().setUp()
        git(self.github.bare, "branch", "main", "stage")
        self.out = self.folder / "deployed"
        self.jira.issues["DEMO-1"]["labels"].append("squad-ask")
        self.set()

    def set(self, **how):
        self.project(**{"agent_review": True, "release": "main", "demo": Demo("run it", 80, visible=("*",), api=()),
                        "deploy": f'echo "$SQUAD_COMMIT" >> {self.out}; echo "It runs at https://example.com."'} | how)

    def squad(self, builds, looks=None):
        return super().squad(builds, looks or [says(True), tours(), says(True)] * 4)

    def main(self, path):
        return git(self.github.bare, "ls-tree", "--name-only", "main", path)

    def yes(self, engine, key="DEMO-1", looks=3):
        self.jira.move(key, "Approved", ROY)
        self.go(engine, looks)

    def releases(self):
        return [pull for pull in self.github.pulls if pull["base"] == "main"]

    def test_an_approval_releases_and_deploys_exactly_what_was_tried(self):
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        self.assertIn("Approving it also releases it to production.", self.report())
        self.assertEqual((self.main("sub.py"), self.out.exists()), ("", False), "nothing moves before the approval")
        self.yes(engine)
        tried = engine.store.note("show:DEMO-1")["commit"]
        self.assertEqual(git(self.github.bare, "rev-parse", "main^{tree}"), git(self.github.bare, "rev-parse", f"{tried}^{{tree}}"))
        self.assertEqual(self.out.read_text().split(), [git(self.github.bare, "rev-parse", "main")])
        self.assertIn("Release: in main and in production. It runs at https://example.com.", self.report())
        self.assertEqual([pull["title"] for pull in self.releases()], ["Release DEMO-1"])
        self.go(engine, looks=3)
        self.assertEqual((len(self.releases()), len(self.out.read_text().split())), (1, 1), "once is enough")

    def test_an_approval_by_the_squad_itself_releases_nothing(self):
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        self.jira.move("DEMO-1", "Approved", BOT)
        self.go(engine, looks=3)
        self.assertEqual((self.releases(), self.main("sub.py")), ([], ""))

    def test_unapproved_work_underneath_never_goes_along(self):
        engine = self.squad([writes(GOOD), writes(MORE)])
        self.start(engine)
        self.jira.add("DEMO-2", "Multiplication", "We need mul.")
        self.jira.issues["DEMO-2"]["labels"].append("squad-ask")
        self.start(engine, "DEMO-2")
        self.yes(engine, "DEMO-2")
        self.assertEqual((self.releases(), self.main("mul.py")), ([], ""))
        self.assertIn("It builds on DEMO-1, which isn't approved yet", self.report("DEMO-2"))
        self.yes(engine, "DEMO-1")
        self.assertEqual((self.main("sub.py"), self.main("mul.py"), len(self.releases())), ("sub.py", "mul.py", 1))
        for key in ("DEMO-1", "DEMO-2"):
            self.assertIn("in main and in production", self.report(key))

    def test_work_that_was_turned_down_still_holds_back_what_builds_on_it(self):
        engine = self.squad([writes(GOOD), writes({"n.txt": "n"})])
        self.start(engine)
        engine.store._run("UPDATE tickets SET state='blocked', commit_sha=NULL, round=2")  # another round forgets the old commit
        self.jira.add("DEMO-2", "Multiplication", "We need mul.")
        self.jira.issues["DEMO-2"]["labels"].append("squad-ask")
        engine.agents["one"].moves = [writes(MORE)]
        self.start(engine, "DEMO-2")
        self.yes(engine, "DEMO-2")
        self.assertEqual(self.main("sub.py"), "")
        self.assertIn("It builds on DEMO-1", self.report("DEMO-2"))

    def test_an_epic_and_then_more_work_after_main_got_a_commit_of_its_own(self):
        self.jira.add("DEMO-10", "Arithmetic", "All of it.", epic=True)
        self.jira.add("DEMO-11", "Subtraction", "We need sub.", parent="DEMO-10")
        self.jira.add("DEMO-12", "Multiplication", "We need mul.", parent="DEMO-10")
        engine = self.squad([writes(GOOD), writes(MORE), writes({"n.txt": "n"})], [says(True), says(True), tours(), says(True)] * 2)
        self.start(engine, "DEMO-10", looks=10)
        self.assertEqual(self.main("sub.py"), "")
        self.yes(engine, "DEMO-10")
        self.assertEqual((self.main("sub.py"), self.main("mul.py")), ("sub.py", "mul.py"))
        self.assertNotIn("Release:", self.report("DEMO-11"))
        engine.agents["critic"].moves = [says(True), tours(), says(True)]
        self.start(engine)
        self.yes(engine)
        self.assertEqual((self.main("n.txt"), [pull["title"] for pull in self.releases()]), ("n.txt", ["Release DEMO-10", "Release DEMO-1"]))

    def test_work_with_nothing_to_show_is_released_without_a_person(self):
        self.set(demo=Demo("run it", 80, visible=("ui/*",), api=("*",)))
        self.start(self.squad([writes(GOOD)], [says(True), nothing_to_show]), looks=6)
        self.assertEqual(self.main("sub.py"), "sub.py")
        self.assertIn("in main and in production", self.report())

    def test_a_single_ticket_is_released_without_a_person(self):
        self.jira.issues["DEMO-1"]["labels"].remove("squad-ask")
        self.start(self.squad([writes(GOOD)]), looks=6)
        self.assertEqual(self.main("sub.py"), "sub.py")
        self.assertIn("in main and in production", self.report())
        self.assertIn("tried by the squad, no approval needed", self.releases()[0]["body"])

    def test_a_single_ticket_never_takes_unapproved_work_along(self):
        engine = self.squad([writes(GOOD), writes(MORE)])
        self.start(engine)
        self.jira.add("DEMO-2", "Multiplication", "We need mul.")
        self.start(engine, "DEMO-2", looks=6)
        self.assertEqual((self.jira.at("DEMO-2")[0], self.releases(), self.main("mul.py")), ("Done", [], ""))
        self.assertIn("It builds on DEMO-1, which isn't approved yet", self.report("DEMO-2"))

    def test_a_failed_check_keeps_it_out_and_says_so(self):
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        self.github.checks = "blocked"
        self.yes(engine)
        self.assertIn("it goes to main next", self.report())
        self.clock.forward(3700)
        self.go(engine, looks=2)
        self.assertEqual(self.main("sub.py"), "")
        self.assertIn("not in main yet: GitHub doesn't let it in, see pull request", self.report())
        self.github.checks = "clean"
        self.clock.forward(3700)
        self.go(engine, looks=2)
        self.assertEqual((self.main("sub.py"), len(self.releases())), ("sub.py", 1))

    def test_it_goes_where_only_the_squad_may_merge(self):
        self.github.checks, self.github.listed = "blocked", True
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        self.yes(engine)
        self.assertEqual((self.main("sub.py"), len(self.releases())), ("sub.py", 1))
        self.assertIn("in main and in production", self.report())

    def test_changes_that_only_main_has_are_never_lost(self):
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        blob = git(self.github.bare, "hash-object", "-w", str(self.folder / "github.key"))
        tree = git(self.github.bare, "rev-parse", "main^{tree}")
        git(self.github.bare, "read-tree", tree)
        git(self.github.bare, "update-index", "--add", "--cacheinfo", f"100644,{blob},hotfix.txt")
        commit = git(self.github.bare, "commit-tree", git(self.github.bare, "write-tree"), "-p", "main", "-m", "hotfix")
        git(self.github.bare, "update-ref", "refs/heads/main", commit)
        self.yes(engine)
        self.assertEqual((self.releases(), self.main("hotfix.txt")), ([], "hotfix.txt"))
        self.assertIn("main has changes that stage doesn't have", self.report())

    def test_a_closed_release_is_not_opened_again(self):
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        self.github.checks = "blocked"
        self.yes(engine)
        self.releases()[0]["state"] = "closed"
        self.go(engine, looks=4)
        self.assertEqual((len(self.releases()), self.main("sub.py")), (1, ""))
        self.assertIn("was closed without merging", self.report())

    def test_lost_answers_release_it_once(self):
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        for method, path in (("POST", "/pulls$"), ("PUT", "/merge$")):
            self.github.fail(method, path, 502, "after")
            self.yes(engine) if method == "POST" else self.go(engine, looks=2)
            self.github.failures = []
        self.go(engine, looks=3)
        self.assertEqual((len(self.releases()), self.main("sub.py"), len(self.out.read_text().split())), (1, "sub.py", 1))

    def test_a_deployment_that_fails_is_said_and_tried_again(self):
        self.set(deploy=f"[ -e {self.out} ] && echo up || {{ echo no room; exit 1; }}")
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        self.yes(engine)
        self.assertIn("in main, but NOT in production yet: no room", self.report())
        self.assertEqual(self.jira.at("DEMO-1")[0], "Done")
        self.out.touch()
        self.jira.board.append("Deployed to Production")
        self.clock.forward(3700)
        self.go(engine, looks=2)
        self.assertIn("in main and in production. up", self.report())
        self.assertEqual(self.jira.at("DEMO-1")[0], "Deployed to Production")

    def test_what_a_person_had_already_brought_to_main_is_deployed_too(self):
        self.set(release="", deploy="")
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        self.yes(engine)
        git(self.github.bare, "update-ref", "refs/heads/main", "refs/heads/stage")
        self.set()
        engine = self.squad([writes(GOOD)])
        self.go(engine, looks=2)
        self.assertEqual((self.releases(), self.out.read_text().split()), ([], [git(self.github.bare, "rev-parse", "main")]))
        self.assertIn("in main and in production", self.report())

    def test_without_a_production_it_says_so(self):
        self.set(deploy="")
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        self.assertIn("Approving it also releases it into main.", self.report())
        self.yes(engine)
        self.assertIn("in main. Nothing was deployed", self.report())

    def test_settings_that_would_release_the_wrong_thing(self):
        text = ('data = "d"\n[jira]\nurl = "https://x"\nemail = "e"\ntoken_file = "t"\nallowed = ["a"]\n[github]\n[agents]\nbuilders = ["c"]\n'
                '[agents.c]\n[reviewer]\nagent = "c"\ntoken_file = "r"\n[projects.P]\nrepo = "o/r"\nimage = "i"\ntest = "t"\n')
        path = self.folder / "s.toml"
        for more, words in (('release = "main"\n', "release needs agent_review"), ('agent_review = true\nrelease = "stage"\n', "other than base"),
                            ('agent_review = true\ndeploy = "x"\n', "deploy needs release")):
            path.write_text(text + more)
            with self.assertRaisesRegex(ValueError, words):
                load(path)
        path.write_text(text + 'agent_review = true\nrelease = "main"\ndeploy = "x"\n')
        self.assertEqual(load(path).projects["P"].release, "main")
