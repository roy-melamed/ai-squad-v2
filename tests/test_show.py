"""Finished work is tried in a real browser before it counts, and what can be seen waits for a person with pictures."""

import dataclasses
import json
import shutil
import subprocess
import threading
import unittest

from squad.agents import Outcome
from squad.agents.claude import Claude, read
from squad.config import Demo, Project, load
from squad.errors import Unavailable
from squad.sandbox import Docker, Shown
from tests.fakes import BOT, ROY, ends, nothing_to_show, says, shows, tours, writes
from tests.test_board import MORE
from tests.test_containers import remove_images
from tests.test_engine import GOOD, Case
from tests.test_review import ReviewCase

PLAIN = "You can subtract now. It can't divide."


class ShowCase(ReviewCase):
    def setUp(self):
        super().setUp()
        self.demo()
        self.jira.issues["DEMO-1"]["labels"].append("squad-ask")

    def demo(self, **how):
        self.project(agent_review=True, demo=Demo(**{"start": "run it", "port": 80, "visible": ("sub.py",), "api": ()} | how))

    def squad(self, builds, looks=(tours(), says(True, PLAIN))):
        return super().squad(builds, [says(True), *looks])

    def pictures(self, key="DEMO-1"):
        return [one["filename"] for one in self.jira.issues[key]["attachment"]]


class OneTicket(ShowCase):
    def test_what_can_be_seen_waits_for_its_person_with_pictures(self):
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        self.assertTrue(self.github.pulls[0]["merged"])
        self.assertEqual(self.jira.at("DEMO-1"), ("Evidence Review", ROY))
        self.assertEqual(self.path(), ["In Progress", "Code Review", "Evidence Review"])
        self.assertEqual(len(self.pictures()), 1)
        self.assertEqual(self.jira.issues["DEMO-1"]["attachment"][0]["is"], "\xff\xd8It adds")
        for words in ("Ready for your approval. ", "move it to Approved.", PLAIN, "It adds", "in the pull request ("):
            self.assertIn(words, self.report())
        for words in ("What changed", "How to try it", "Files"):
            self.assertNotIn(words, self.report(), "nobody has to read more than what they decide about")
        self.assertIn("sub.py", self.sandbox.shows[0][1], "it tries what was merged")
        self.go(engine, looks=3)
        self.assertEqual(self.jira.at("DEMO-1"), ("Evidence Review", ROY))
        self.jira.move("DEMO-1", "Approved", ROY)
        self.go(engine, looks=2)
        self.assertEqual((self.row(engine)["state"], self.jira.at("DEMO-1")[0]), ("merged", "Done"))
        self.assertIn("Approved. This ticket is finished.", self.report())

    def test_a_single_ticket_is_tried_and_then_finished_without_a_person(self):
        self.jira.issues["DEMO-1"]["labels"].remove("squad-ask")
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        self.assertEqual((self.row(engine)["state"], self.jira.at("DEMO-1")), ("merged", ("Done", BOT)))
        self.assertNotIn("Evidence Review", self.path())
        for words in ("A single ticket needs no approval", PLAIN, "It adds", "in the pull request ("):
            self.assertIn(words, self.report())
        for words in ("Ready for your approval", "changed nothing that a picture", "What changed"):
            self.assertNotIn(words, self.report())

    def test_a_single_ticket_that_is_not_right_still_stops(self):
        self.jira.issues["DEMO-1"]["labels"].remove("squad-ask")
        engine = self.squad([writes(GOOD)], [tours(), says(False, "It is a dropdown.")])
        self.start(engine)
        self.assertEqual((self.row(engine)["state"], self.jira.at("DEMO-1")[1]), ("blocked", ROY))
        self.assertIn("isn't right yet: It is a dropdown.", self.report())

    def media(self):
        body = next(c["body"] for c in reversed(self.jira.issues["DEMO-1"]["comments"]) if c["author"]["accountId"] == BOT)
        return [node["content"][0]["attrs"] for node in body["content"] if node["type"] == "mediaSingle"]

    def test_the_comment_shows_the_pictures_themselves(self):
        self.start(self.squad([writes(GOOD)]))
        [picture] = self.media()
        self.assertEqual((picture["type"], picture["id"][-28:]), ("file", "-0000-4000-8000-000000000000"))

    def test_a_jira_that_shows_no_pictures_in_comments_gets_links(self):
        self.jira.no_media = True
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        self.assertEqual((self.row(engine)["state"], self.media()), ("review", []))
        self.assertIn("Picture: It adds (", self.report())

    def test_nobody_but_the_person_approves_it(self):
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        self.jira.move("DEMO-1", "Approved", BOT)
        self.go(engine, looks=2)
        self.assertEqual(self.row(engine)["state"], "review")

    def test_what_cannot_be_seen_is_done_once_the_demo_still_opens(self):
        self.demo(visible=("ui/*",))
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        self.assertEqual(self.jira.at("DEMO-1"), ("Done", BOT))
        self.assertEqual((len(self.sandbox.shows), len(self.pictures()), len(engine.agents["critic"].tasks)), (1, 1, 1))
        self.assertIn("the demo still opens", self.report())

    def test_a_demo_that_no_longer_opens_is_never_done(self):
        self.demo(visible=("ui/*",))
        self.sandbox.shown = [shows("no answer", started=False)]
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        self.assertEqual((self.row(engine)["state"], self.jira.at("DEMO-1")), ("blocked", ("Code Review", ROY)))
        self.assertIn("does not start: no answer", self.report())

    def test_the_agents_get_the_ticket_and_the_pictures(self):
        engine = self.squad([writes(GOOD)])

        def look(task, cancel):
            self.assertEqual((task.folder / "squad-pictures" / "1.jpg").read_bytes(), b"\xff\xd8It adds")
            self.assertIn("words on the page", task.prompt)
            return says(True, PLAIN)(task, cancel)
        engine.agents["critic"].moves[-1] = look
        self.start(engine)
        self.assertEqual(self.row(engine)["state"], "review")
        for task in engine.agents["critic"].tasks[1:]:
            self.assertIn("We need sub(a, b).", task.prompt)
            self.assertLessEqual(task.usd, 0.5)

    def test_steps_that_fail_are_written_again(self):
        self.sandbox.shown = [shows("step 2: nothing is called 'Go'")]
        engine = self.squad([writes(GOOD)], [tours(), tours(), says(True, PLAIN)])
        self.start(engine)
        self.assertEqual(self.row(engine)["state"], "review")
        self.assertIn("nothing is called", engine.agents["critic"].tasks[2].prompt)
        self.assertIn("Oops", engine.agents["critic"].tasks[2].prompt)

    def test_work_that_keeps_failing_in_the_browser_is_not_called_finished(self):
        self.sandbox.shown = [shows("step 2: no")] * 3
        engine = self.squad([writes(GOOD)], [tours()])
        self.start(engine)
        self.assertEqual((self.row(engine)["state"], len(self.sandbox.shows)), ("blocked", 3))
        self.assertIn("does not do what it should: step 2: no", self.report())

    def test_no_picture_is_no_evidence(self):
        engine = self.squad([writes(GOOD)], [tours({"do": "open", "on": "/"})])
        self.start(engine)
        self.assertEqual(self.row(engine)["state"], "blocked")
        self.assertIn("take no picture", self.report())

    def test_pictures_that_show_it_wrong_are_there_to_see_and_a_comment_repairs_it(self):
        engine = self.squad([writes(GOOD), writes({"sub.py": "def sub(a, b):\n    return -(b - a)\n"})],
                            [tours(), says(False, "It is a dropdown."), says(True), tours(), says(True, PLAIN)])
        self.start(engine)
        self.assertEqual((self.row(engine)["state"], self.jira.at("DEMO-1")[1]), ("blocked", ROY))
        for words in ("isn't right yet: It is a dropdown.", "It adds"):
            self.assertIn(words, self.report())
        self.jira.comment("DEMO-1", ROY, "Repair that")
        self.start(engine, looks=5)
        self.assertIn("It is a dropdown.", engine.agents["one"].tasks[1].prompt)
        self.assertIn("Repair that", engine.agents["one"].tasks[1].prompt)
        self.assertEqual((self.row(engine)["state"], self.jira.at("DEMO-1")), ("review", ("Evidence Review", ROY)))
        self.assertEqual([pull["merged"] for pull in self.github.pulls], [True, True])
        self.assertIn(PLAIN, self.report(round=2))

    def test_given_back_without_a_word_it_is_only_tried_again(self):
        self.sandbox.shown = [shows("no answer", started=False)]
        engine = self.squad([writes(GOOD)], [tours(), tours(), says(True, PLAIN)])
        self.start(engine)
        self.assertEqual(self.row(engine)["state"], "blocked")
        self.start(engine)
        self.assertEqual((self.row(engine)["state"], len(engine.agents["one"].tasks)), ("review", 1))

    def test_a_comment_on_the_evidence_starts_another_round(self):
        engine = self.squad([writes(GOOD), writes({"n.txt": "n"})], [tours(), says(True, PLAIN), says(True), says(True, PLAIN)])
        self.demo(visible=("sub.py",))
        self.start(engine)
        self.jira.comment("DEMO-1", ROY, "Add n")
        self.start(engine, looks=5)
        self.assertEqual((self.stage("n.txt"), len(self.github.pulls)), ("n", 2))

    def test_a_refused_picture_keeps_it_from_the_person_and_nothing_is_paid_twice(self):
        engine = self.squad([writes(GOOD)])
        self.jira.fail("POST", "attachments", 403)
        self.start(engine)
        self.assertEqual((self.row(engine)["state"], self.jira.at("DEMO-1")), ("show", ("Code Review", BOT)))
        self.jira.failures = []
        self.clock.forward(3600)
        self.go(engine, looks=2)
        self.assertEqual((self.row(engine)["state"], len(engine.agents["critic"].tasks)), ("review", 3))

    def test_a_lost_answer_does_not_add_the_picture_twice(self):
        engine = self.squad([writes(GOOD)])
        self.jira.fail("POST", "attachments", 502, "after")
        self.start(engine)
        self.jira.failures = []
        self.clock.forward(3600)
        self.go(engine, looks=2)
        self.assertEqual((self.row(engine)["state"], len(self.pictures())), ("review", 1))

    def test_a_pause_does_not_stay_in_the_report(self):
        engine = self.squad([writes(GOOD)], [ends(Outcome.LIMIT, "limit"), tours(), says(True, PLAIN)])
        self.start(engine)
        self.assertEqual(self.row(engine)["state"], "show")
        self.clock.forward(16 * 60)
        self.go(engine, looks=2)
        self.assertEqual(self.row(engine)["state"], "review")
        self.assertNotIn("limit", self.report())

    def test_an_agent_that_declines_does_not_go_round_in_circles(self):
        engine = self.squad([writes(GOOD)], [ends(Outcome.REFUSED, "no")])
        self.start(engine)
        self.assertEqual((self.row(engine)["state"], len(engine.agents["critic"].tasks)), ("blocked", 2))

    def test_the_running_demo_is_brought_up_to_date_first(self):
        out = self.folder / "updated"
        self.demo(update=f'echo "$SQUAD_COMMIT" > {out}; echo "it runs the new version"')
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        self.assertIn("The demo you can open: it runs the new version", self.report())
        self.assertEqual(out.read_text().strip(), engine.store.note("show:DEMO-1")["commit"])

    def test_a_running_demo_that_stays_old_is_said_plainly(self):
        self.demo(update="echo compose.yaml changed; exit 3")
        engine = self.squad([writes(GOOD)])
        self.start(engine)
        self.assertEqual(self.row(engine)["state"], "review")
        self.assertIn("The demo you can open: NOT updated: compose.yaml changed", self.report())


    def test_a_call_with_another_answer_than_planned_never_reaches_the_person_as_finished(self):
        self.demo(visible=("ui/*",), api=("sub.py",))
        self.sandbox.shown = [shows("step 1: GET /sub answered 500, not 200")] * 3
        engine = self.squad([writes(GOOD)], [tours()] + [nothing_to_show] * 2)
        self.start(engine)
        self.assertEqual((self.row(engine)["state"], len(self.sandbox.shows)), ("blocked", 3), "giving up is no way round it")
        self.assertIn("answered 500, not 200", self.report())

    def test_long_answers_and_many_calls_stay_short(self):
        self.demo(visible=("ui/*",), api=("sub.py",))
        call = {"request": "GET /all", "headers": ["Authorization", "Content-Type"], "body": "", "status": 302,
                "location": "https://example.com/x", "answer": "y" * 3000, "length": 9000}
        self.sandbox.shown = [Shown(True, calls=(call,) * 5)]
        self.start(self.squad([writes(GOOD)]))
        self.assertEqual((self.report().count("GET /all"), self.report().count("y" * 500 + " ... (cut)")), (3, 3))
        for words in ("(with Authorization)", "Answer: 302, leads to https://example.com/x", "aren't shown: 2"):
            self.assertIn(words, self.report())
        self.assertLess(len(self.report()), 3000)


class Epics(ShowCase):
    def setUp(self):
        super().setUp()
        self.jira.add("DEMO-10", "Arithmetic", "Everything a calculator needs.", epic=True)
        self.jira.add("DEMO-11", "Subtraction", "We need sub.", parent="DEMO-10")
        self.jira.add("DEMO-12", "Multiplication", "We need mul.", parent="DEMO-10")

    def test_an_epic_is_tried_once_as_a_whole(self):
        engine = self.squad([writes(GOOD), writes(MORE)], [says(True), tours(), says(True, PLAIN)])
        self.start(engine, "DEMO-10", looks=10)
        self.assertEqual([self.jira.at(k)[0] for k in ("DEMO-11", "DEMO-12", "DEMO-10")], ["Done", "Done", "Evidence Review"])
        self.assertEqual((len(self.sandbox.shows), len(self.pictures("DEMO-10"))), (1, 1))
        self.assertIn("mul.py", self.sandbox.shows[0][1])
        for words in ("Everything a calculator needs.", "We need sub.", "We need mul."):
            self.assertIn(words, engine.agents["critic"].tasks[2].prompt)
        for words in (PLAIN, "It adds", "DEMO-11: Subtraction"):
            self.assertIn(words, self.report("DEMO-10"))
        self.jira.move("DEMO-10", "Approved", ROY)
        self.go(engine, looks=2)
        self.assertIn("This epic is finished", self.report("DEMO-10"))

    def test_an_epic_that_cannot_be_seen_asks_nobody(self):
        self.demo(visible=("ui/*",))
        engine = self.squad([writes(GOOD), writes(MORE)], [says(True)])
        self.start(engine, "DEMO-10", looks=10)
        self.assertEqual((self.row(engine, "DEMO-10")["state"], self.jira.at("DEMO-10")[0]), ("merged", "Done"))
        self.assertEqual(self.jira.at("DEMO-10")[1], BOT)
        self.assertIn("nothing that a picture or an API call could show", self.report("DEMO-10"))

    def test_an_epic_that_changes_only_an_api_waits_with_the_call_and_its_real_answer(self):
        self.demo(visible=("ui/*",), api=("*.py",))
        plan = tours({"do": "call", "on": "POST /sub", "body": '{"a": 5, "b": 2}', "status": 200, "text": "the agent says 99"})
        engine = self.squad([writes(GOOD), writes(MORE)], [says(True), plan, says(True, PLAIN)])
        self.start(engine, "DEMO-10", looks=10)
        self.assertEqual((self.row(engine, "DEMO-10")["state"], self.jira.at("DEMO-10")), ("review", ("Evidence Review", ROY)))
        self.assertEqual(self.pictures("DEMO-10"), [])
        self.assertIn("mul.py", self.sandbox.shows[0][1], "it calls what was merged")
        for words in ("Ready for your approval. ", PLAIN, 'POST /sub\n{"a": 5, "b": 2}\n\nAnswer: 200\n{"result": 3}'):
            self.assertIn(words, self.report("DEMO-10"))
        self.assertNotIn("99", self.report("DEMO-10"), "only what really came back is shown")
        self.assertIn('\\"result\\": 3', engine.agents["critic"].tasks[-1].prompt)
        self.go(engine, looks=3)
        self.assertEqual(self.jira.at("DEMO-10"), ("Evidence Review", ROY))
        self.jira.move("DEMO-10", "Approved", ROY)
        self.go(engine, looks=2)
        self.assertEqual((self.row(engine, "DEMO-10")["state"], self.jira.at("DEMO-10")[0]), ("merged", "Done"))

    def test_an_epic_without_a_picture_or_a_call_to_show_asks_nobody(self):
        self.demo(visible=("ui/*",), api=("*.py",))
        engine = self.squad([writes(GOOD), writes(MORE)], [says(True), nothing_to_show])
        self.start(engine, "DEMO-10", looks=10)
        self.assertEqual((self.row(engine, "DEMO-10")["state"], self.jira.at("DEMO-10")), ("merged", ("Done", BOT)))
        self.assertEqual(len(engine.agents["critic"].tasks), 3)
        self.assertIn("nothing that a picture or an API call could show", self.report("DEMO-10"))


class Words(unittest.TestCase):
    def test_the_steps_come_out_of_claudes_answer(self):
        steps = [{"do": "open", "on": "/"}]
        result = read(json.dumps({"type": "result", "subtype": "success", "total_cost_usd": 0.1, "structured_output": {"steps": steps}}))
        self.assertEqual((result.outcome, result.tour), (Outcome.DONE, ({"do": "open", "on": "/"},)))
        command = Claude("claude", {"key_file": "k", "pay_with": "plan"}, None).command(1, tour=True)
        self.assertIn("Read,Glob,Grep", command)
        self.assertIn("leads to", command[-1])


class Settings(Case):
    def test_a_demo_in_the_settings(self):
        text = ('data = "d"\n[jira]\nurl = "https://x"\nemail = "e"\ntoken_file = "t"\nallowed = ["a"]\n[github]\n[agents]\nbuilders = ["c"]\n'
                '[agents.c]\n[reviewer]\nagent = "c"\ntoken_file = "r"\n[projects.P]\nrepo = "o/r"\nimage = "i"\ntest = "t"\nagent_review = {}\n'
                '[projects.P.demo]\nstart = "s"\nport = 80\nvisible = ["ui/*"]\nbeside_env = {{ A = "b" }}\n')
        path = self.folder / "s.toml"
        path.write_text(text.format("true"))
        demo = load(path).projects["P"].demo
        self.assertEqual((demo.port, demo.visible, demo.beside_env, demo.path), (80, ("ui/*",), {"A": "b"}, "/"))
        self.assertEqual(demo.api, ("*",), "a project that says nothing about its API is asked about every change")
        path.write_text(text.format("false"))
        with self.assertRaisesRegex(ValueError, "needs agent_review"):
            load(path)


PAGE = """
import http.server, urllib.request
HTML = b'''<!doctype html><title>t</title><label for=q>Long address</label><input id=q placeholder="Paste it">
<button onclick="r.textContent='Short: '+q.value; a.href='/go'; a.textContent='open it'">Shorten</button><p id=r></p><a id=a></a>'''
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        sent = self.rfile.read(int(self.headers["Content-Length"])).decode()
        self.send_response(201); self.send_header("Content-Type", self.headers["Content-Type"]); self.end_headers()
        self.wfile.write(b'{"items": [{"id": 7}], "sent": %s}' % sent.encode())
    def do_GET(self):
        if self.path == "/items/7":
            self.send_response(200); self.end_headers(); self.wfile.write(self.headers.get("X-Key", "-").encode()); return
        if self.path == "/go":
            self.send_response(302); self.send_header("Location", "https://example.com/x"); self.end_headers(); return
        self.send_response(200); self.send_header("Content-Security-Policy", "default-src 'self' 'unsafe-inline'"); self.end_headers(); self.wfile.write(HTML)
http.server.HTTPServer(("127.0.0.1", 8000), H).serve_forever()
"""
STEPS = [{"do": "open", "on": "/"}, {"do": "see", "text": "paste it"}, {"do": "fill", "on": "Long address", "text": "abc"},
         {"do": "click", "on": "Shorten"}, {"do": "see", "text": "Short: abc"}, {"do": "not see", "text": "Paste it"},
         {"do": "leads to", "on": "open it", "text": "https://example.com/x"}, {"do": "picture", "text": "Shortened"}]


def ready() -> bool:
    return bool(shutil.which("docker")) and not subprocess.run(
        ["docker", "image", "inspect", "squad-browser", "python:3.12-slim"], capture_output=True).returncode


@unittest.skipUnless(ready(), "needs Docker and the image from ops/browser.Dockerfile")
class Browser(Case):
    def setUp(self):
        super().setUp()
        self.docker = Docker(threading.Event(), self.folder / "data")
        self.addCleanup(remove_images, self.docker)
        self.files = self.folder / "files"
        self.files.mkdir()
        (self.files / "app.py").write_text(PAGE)

    def show(self, steps, **how):
        demo = Demo(**{"start": "python3 app.py", "port": 8000, "wait": 30} | how)
        project = Project("DEMO", "roy/demo", "python:3.12-slim", "true", demo=demo)
        try:
            return self.docker.show("python:3.12-slim", project, self.files, "DEMO-1", steps, "squad-browser", 120)
        finally:
            self.assertEqual(self.docker._docker("ps", "-aq", "--filter", f"name=^/?{self.docker.mark}-"), "", "nothing is left over")

    def test_every_kind_of_step(self):
        shown = self.show(STEPS)
        self.assertEqual((shown.started, shown.error, shown.faults), (True, "", ()))
        [(caption, picture, words)] = shown.pictures
        self.assertEqual((caption, picture[:2]), ("Shortened", b"\xff\xd8"))
        self.assertIn("Short: abc", words)

    def test_api_calls_are_recorded_as_they_were_sent_and_answered(self):
        make = {"do": "prepare", "on": "POST /items", "body": '{"a": 1}', "status": 201}
        shown = self.show([make, {"do": "call", "on": "GET /items/{{items.0.id}}", "headers": {"X-Key": "k{{sent.a}}"}, "status": 200, "text": "k1"},
                           {"do": "call", "on": "GET /go", "status": 302}])
        self.assertEqual((shown.error, shown.pictures, len(shown.calls)), ("", (), 2))
        self.assertEqual(shown.calls[0], {"request": "GET /items/7", "headers": ["X-Key"], "body": "", "status": 200, "location": "",
                                          "answer": "k1", "length": 2})
        self.assertEqual(shown.calls[1]["location"], "https://example.com/x")
        for wrong, why in (({"status": 200}, "answered 201, not 200"), ({"text": "gone"}, "does not contain 'gone'"),
                           ({"on": "GET https://example.com/"}, "a path in the app"), ({"on": "GET /{{nope}}"}, "no earlier answer")):
            shown = self.show([make | {"do": "call"} | wrong])
            self.assertIn(why, shown.error)
            self.assertEqual(shown.calls, ())

    def test_a_fault_is_named(self):
        shown = self.show([STEPS[0], {"do": "leads to", "on": "css=a", "text": "https://example.com/y"}])
        self.assertIn("step 2", shown.error)
        shown = self.show([STEPS[0], {"do": "picture", "text": "Before"}, {"do": "see", "text": "a dropdown"}])
        self.assertIn("does not show 'a dropdown'", shown.error)
        self.assertIn("Shorten", shown.shows)

    def test_an_app_that_does_not_start_says_why(self):
        shown = self.show(STEPS, start="echo the database is gone >&2; exit 1", wait=2)
        self.assertFalse(shown.started)
        self.assertIn("the database is gone", shown.error)

    def test_something_beside_it_and_no_way_out(self):
        (self.files / "probe.py").write_text(
            "import socket, urllib.request\nurllib.request.urlopen('http://127.0.0.1:5000', timeout=20)\n"
            "try:\n    socket.create_connection(('1.1.1.1', 53), 2); print('OUT')\nexcept OSError:\n    import app\n")
        shutil.copy(self.files / "app.py", self.files / "beside.py")
        image = "python:3.12-slim"
        self.docker._docker("rmi", f"{self.docker.mark}-beside-test")
        subprocess.run(["docker", "build", "-q", "-t", f"{self.docker.mark}-beside-test", "-"], check=True, capture_output=True,
                       input=f'FROM {image}\nCMD ["python3", "-m", "http.server", "5000"]\n'.encode())
        shown = self.show(STEPS[:2] + STEPS[-1:], start="sleep 2; python3 probe.py", beside=f"{self.docker.mark}-beside-test")
        self.assertEqual((shown.started, shown.error, len(shown.pictures)), (True, "", 1))

    def test_a_browser_that_breaks_says_nothing_about_the_work(self):
        project = Project("DEMO", "roy/demo", "i", "true", demo=Demo("python3 app.py", 8000))
        with self.assertRaises(Unavailable):
            self.docker.show("python:3.12-slim", project, self.files, "DEMO-1", STEPS, "python:3.12-slim", 60)



del Case, ReviewCase, ShowCase  # base classes, not tests
