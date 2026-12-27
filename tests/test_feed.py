"""The live feed: what a person sees of an agent at work, and that watching never gets in the way."""

import io
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from squad import feed as feeds
from squad.agents import Outcome
from squad.agents.claude import steps
from squad.feed import Feed, plain
from squad.watch import Tail, show, watch
from tests.fakes import ScriptedAgent, ends, writes
from tests.test_engine import GOOD, Case

KEY = "sk-ant-oat01-abcdefghijklmnop"


def said():
    return lambda line: [("says", line)]


def tool(name, **given):
    return json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name, "input": given}]}})


class Alone(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.feed = Feed(self.folder)

    def live(self, keys=(), **about):
        live = self.feed.follow(lambda: list(keys), **{"run": 1, "key": "DEMO-1", "role": "builder", **about})
        self.addCleanup(live.end, "cut off")
        return live

    def entries(self):
        tail = Tail(self.feed.path)
        self.addCleanup(tail.close)
        return tail.read()

    def kinds(self):
        return [(entry["kind"], entry.get("text")) for entry in self.entries()]


class WhatGetsIn(Alone):
    def test_steps_in_order_whatever_the_size_of_the_pieces(self):
        for size in (1, 7, 10_000):
            with self.subTest(size=size):
                self.feed.path.unlink(missing_ok=True)
                live = self.live()
                send, output = live(said()), "one\ntwo é\nthree\n".encode()
                for n in range(0, len(output), size):
                    send(output[n:n + size])
                live.end("done", "All of it.", 0.5)
                self.assertEqual(self.kinds(), [("start", None), ("says", "one"), ("says", "two é"), ("says", "three"), ("end", "All of it.")])

    def test_only_the_service_can_read_it(self):
        before = os.umask(0)
        self.addCleanup(os.umask, before)
        self.live().end("done")
        self.assertEqual(stat.S_IMODE(self.feed.path.stat().st_mode), 0o600)

    def test_keys_are_taken_out_wherever_they_show(self):
        pem = "-----BEGIN KEY-----\nMIIEowIBAAKCAQEA\nqqqqqqqqqqqqqqqq\n-----END KEY-----"
        live = self.live([KEY, pem, "short"], title=f"Use {KEY}")
        send = live(said())
        for text in (KEY, f"a{KEY}b", KEY[:9] + "\u200b" + KEY[9:], KEY[:9] + "\x1b" + KEY[9:], "x" * (feeds.LONGEST - 10) + KEY,
                     "MIIEowIBAAKCAQEA", "qqqqqqqqqqqqqqqq", "ghp_" + "a" * 36, "a short word"):
            send(text.encode() + b"\n")
        live.end("done", f"The key is {KEY}")
        raw = self.feed.path.read_text()
        for part in (KEY, KEY[:12], "MIIE", "qqqq", "ghp_"):
            self.assertNotIn(part, raw)
        self.assertIn("a short word", raw)

    def test_without_the_keys_it_shows_nothing(self):
        def unreadable():
            raise PermissionError("jira.key")
        live = self.feed.follow(unreadable, run=1)
        live(said())(b"anything\n")
        live.end("done")
        self.assertFalse(self.feed.path.exists())

    def test_nothing_a_terminal_would_obey(self):
        nasty = "\x1b]0;title\x07\x1b[2J\x9b31mred\r\x08\u202eback\u2028next\x00"
        self.assertEqual(plain(nasty), "]0;title[2J31mred back next")
        live = self.live(title=nasty)
        live(said())(nasty.encode() + b"\n")
        live.end("done", nasty)
        # And once more when it is shown, in case somebody else wrote into the file.
        with self.feed.path.open("a") as file:
            file.write(json.dumps({"at": 1, "run": nasty, "kind": nasty, "key": nasty, "role": nasty, "text": nasty}) + "\n")
        for entry in self.entries():
            self.assertTrue(show(entry).replace("\n", "").isprintable(), ascii(show(entry)))

    def test_claudes_output_shows_names_and_words_but_no_content(self):
        text = json.dumps({"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "hm"}, {"type": "text", "text": "I start."}]}})
        self.assertEqual(steps(text), [("says", "I start.")])
        self.assertEqual(steps(tool("Edit", file_path="/work/a/b.py", old_string="SECRET", new_string="OTHER")), [("edits", "a/b.py")])
        self.assertEqual(steps(tool("Read", file_path="/etc/passwd")), [("reads", "/etc/passwd")])
        self.assertEqual(steps(tool("Grep", pattern="def x")), [("searches for", "def x")])
        self.assertEqual(steps(tool("New", x="SECRET")), [("uses", "New")])
        self.assertEqual(steps(tool("StructuredOutput", summary="x")), [])
        result = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "SECRET", "is_error": True}, {"type": "tool_result", "content": "SECRET"}]}}
        self.assertEqual(steps(json.dumps(result)), [("gets", "an error from that step")])


class NeverInTheWay(Alone):
    def test_its_size_is_bounded(self):
        with mock.patch.object(feeds, "KEEP", 5000):
            for n in range(200):
                self.feed.write(kind="says", text=f"{n} " + "x" * 100)
        sizes = [file.stat().st_size for file in self.folder.iterdir()]
        self.assertEqual(len(sizes), 2)
        self.assertLess(max(sizes), 5000)
        self.assertTrue(self.entries()[-1]["text"].startswith("199 "))

    def test_output_nobody_understands(self):
        def picky(line):
            return [("says", json.loads(line)["text"])]
        live = self.live()
        send = live(picky)
        for piece in (b"\xff\xfe\x00 garbage\n", b"{half\n", b"[]\n", b"\n\n", b'{"text": null}\n', b'{"text": "good"}\n'):
            send(piece)
        live.end("done")
        self.assertEqual(self.kinds(), [("start", None), ("says", "None"), ("says", "good"), ("end", "")])

    def test_a_line_without_an_end_is_left_out(self):
        with mock.patch.object(feeds, "LINE", 1000):
            live = self.live()
            send = live(said())
            for _ in range(50):
                send(b"y" * 100)
            send(b"\nafter\n")
            live.end("done")
        self.assertIn(("missed", None), self.kinds())
        self.assertIn(("says", "after"), self.kinds())
        self.assertLess(self.feed.path.stat().st_size, 5000)

    def test_a_full_disk(self):
        self.feed.path.symlink_to("/dev/full")
        live = self.live()
        send = live(said())
        send(b"lost\n")
        time.sleep(0.2)
        self.feed.path.unlink()  # there is space again
        send(b"kept\n")
        live.end("done")
        self.assertEqual(self.kinds(), [("missed", None), ("says", "kept"), ("end", "")])

    def test_a_disk_that_fills_in_the_middle_of_a_line(self):
        real, torn = os.write, []

        def half(file, data):
            if not torn and b"broken" in data:
                torn.append(1)
                return real(file, data[:20])
            return real(file, data)
        with mock.patch.object(feeds.os, "write", half):
            live = self.live()
            live(said())(b"broken\nwhole\n")
            live.end("done")
        self.assertEqual(self.kinds(), [("start", None), ("missed", None), ("says", "whole"), ("end", "")])

    def test_a_disk_that_hangs(self):
        os.mkfifo(self.feed.path)  # opening it waits for a reader, and there is none
        started = time.monotonic()
        live = self.live()
        send = live(said())
        for _ in range(5000):
            send(b"x" * 60_000 + b"\n")
        self.assertLess(time.monotonic() - started, 1, "handing over output never waits")
        self.assertLessEqual(live._todo.qsize(), feeds.PIECES)
        live.end("done")
        self.assertLess(time.monotonic() - started, 4)
        reader = os.open(self.feed.path, os.O_RDONLY | os.O_NONBLOCK)  # the disk answers again, so the thread can finish
        while live._thread.is_alive():
            try:
                os.read(reader, 1 << 20)
            except BlockingIOError:
                time.sleep(0.01)
            self.assertLess(time.monotonic() - started, 30)
        os.close(reader)


class InTheSquad(Case):
    def entries(self, engine):
        tail = Tail(engine.feed.path)
        self.addCleanup(tail.close)
        return tail.read()

    def test_every_run_shows_who_works_on_what(self):
        def talks(task, cancel):
            task.live(said())(b"I add sub. My key is agent-token-1234\n")
            return writes(GOOD)(task, cancel)
        engine = self.engine(ScriptedAgent("one", talks))
        self.jira.label("DEMO-1")
        self.go(engine)
        self.assertEqual(self.row(engine)["state"], "review")
        start, says, end = self.entries(engine)
        self.assertEqual([start[name] for name in ("kind", "key", "role", "agent", "level", "title")],
                         ["start", "DEMO-1", "builder", "one", "standard", "Add subtraction"])
        self.assertEqual((says["kind"], says["text"]), ("says", "I add sub. My key is [key]"))
        self.assertEqual((end["outcome"], end["text"], end["usd"]), ("done", "Did what the ticket asks.", 0.25))

    def test_a_question_and_a_fault_end_the_run_too(self):
        def fault(task, cancel):
            raise RuntimeError("odd")
        for move, outcome in ((ends(Outcome.QUESTION, "Which one?"), "question"), (fault, "cut off")):
            engine = self.engine(ScriptedAgent("one", move))
            self.jira.label("DEMO-1")
            self.go(engine)
            self.assertEqual(self.entries(engine)[-1]["outcome"], outcome)

    def test_work_goes_on_when_the_feed_is_broken(self):
        (self.folder / "data").mkdir()
        (self.folder / "data" / feeds.NAME).mkdir()  # nothing can be written there
        engine = self.engine(ScriptedAgent("one", writes(GOOD)))
        self.jira.label("DEMO-1")
        self.go(engine)
        self.assertEqual(self.row(engine)["state"], "review", self.row(engine)["reason"])

    def test_work_goes_on_when_the_feed_has_a_fault_of_its_own(self):
        engine = self.engine(ScriptedAgent("one", writes(GOOD)))
        self.jira.label("DEMO-1")
        with mock.patch.object(feeds, "TOKENS", None):
            self.go(engine)
        self.assertEqual(self.row(engine)["state"], "review", self.row(engine)["reason"])
        self.assertIn("can't be watched any more", self.log.getvalue())


class Watching(Alone):
    def test_a_full_file_that_is_put_aside_loses_nothing(self):
        tail, seen = Tail(self.feed.path), []
        self.addCleanup(tail.close)
        with mock.patch.object(feeds, "KEEP", 3000):
            for n in range(300):
                self.feed.write(kind="says", text=str(n))
                if n % 7 == 0:
                    seen += tail.read()
        seen += tail.read()
        self.assertEqual([entry["text"] for entry in seen], [str(n) for n in range(300)])

    def test_half_a_line_waits_for_its_other_half(self):
        tail = Tail(self.feed.path)
        self.addCleanup(tail.close)
        self.assertEqual(tail.read(), [])
        with self.feed.path.open("ab", 0) as file:
            file.write(b'{"at": 1, "kind"')
            self.assertEqual(tail.read(), [])
            file.write(b': "says"}\nnull\n{"at": "x"}\n')
            self.assertEqual(tail.read(), [{"at": 1, "kind": "says"}])

    def test_the_view_shows_earlier_and_new_steps_and_who_is_at_work(self):
        self.live(title="Add it", agent="one", level="standard").end("approved", "Read it.", 0.1)
        stop, out = threading.Event(), io.TextIOWrapper(io.BytesIO(), "utf-8", write_through=True)

        def shown(words):
            end = time.monotonic() + 5
            while words not in out.buffer.getvalue().decode():
                self.assertLess(time.monotonic(), end, out.buffer.getvalue().decode())
                time.sleep(0.02)
        with redirect_stdout(out):
            view = threading.Thread(target=watch, args=(self.folder, stop))
            view.start()
            self.addCleanup(view.join)
            self.addCleanup(stop.set)
            shown("DEMO-1    builder   starts: Add it (one, standard)")
            shown("approved it, $0.10: Read it.")
            shown("No agent is at work right now")
            live = self.live(run=2, role="reviewer")
            live(lambda line: [("reads", line)])(b"calc.py\n")
            shown("DEMO-1    reviewer  reads calc.py")
            stop.set()
            view.join()
        self.assertEqual(out.buffer.getvalue().decode().count("No agent is at work"), 1)

    def test_another_user_is_told_why_there_is_nothing_to_see(self):
        out = io.TextIOWrapper(io.BytesIO(), "utf-8", write_through=True)
        with redirect_stdout(out), mock.patch("squad.watch.open", side_effect=PermissionError, create=True):
            self.assertEqual(watch(self.folder, threading.Event()), 1)
        self.assertIn("run this as that user", out.buffer.getvalue().decode())

    def test_long_text_is_wrapped_under_itself(self):
        lines = show({"at": 1, "kind": "says", "key": "DEMO-1", "role": "builder", "text": "word " * 60}, 80).split("\n")
        self.assertGreater(len(lines), 4)
        self.assertLessEqual(max(map(len, lines)), 80)
        self.assertTrue(all(line.startswith(" " * 30) for line in lines[1:]))


del Alone, Case  # base classes, not tests


if __name__ == "__main__":
    unittest.main()
