"""Shows the live feed in a terminal. It only reads one file, so it can't disturb the squad.

The feed is cleaned when it is written. It is cleaned again here, because a terminal obeys what it is shown.
"""

import json
import os
import shutil
import sys
import textwrap
import time
from pathlib import Path

from .feed import NAME, plain

LOOK = 0.5     # seconds between two looks at the file
EARLIER = 60   # entries from before that are shown at the start

ENDS = {"done": "finished", "approved": "approved it", "changes": "wants changes", "question": "has a question",
        "limit": "stopped at the usage limit", "outage": "stopped, its provider is down", "sign-in": "could not sign in",
        "refused": "declined the ticket", "timeout": "stopped at the time limit", "budget": "stopped at the cost limit",
        "broken": "ended without a usable answer", "cut off": "was cut off"}
GOOD = ("done", "approved")
BOLD, DIM, GREEN, YELLOW, CYAN = "1", "2", "32", "33", "36"
LOOKS = {"start": BOLD, "says": "", "edits": CYAN, "writes": CYAN, "missed": YELLOW}  # everything else is dim
IDLE = "No agent is at work right now. In between, the squad itself runs the tests and publishes."


class Tail:
    """What is new in the feed, also when a full file was put aside for a new one."""

    def __init__(self, path: Path):
        self.path, self._file, self._rest = path, None, b""

    def read(self) -> list[dict]:
        found = []
        while True:
            if not self._file:
                try:
                    self._file = open(self.path, "rb")
                except FileNotFoundError:
                    return found
            found += self._lines()
            try:
                if os.stat(self.path).st_ino == os.fstat(self._file.fileno()).st_ino:
                    return found
            except FileNotFoundError:  # put aside a moment ago, and the new one isn't there yet
                return found
            found += self._lines()  # what came between the two looks
            self.close()

    def close(self) -> None:
        if self._file:
            self._file.close()
        self._file, self._rest = None, b""

    def _lines(self) -> list[dict]:
        *lines, self._rest = (self._rest + self._file.read()).split(b"\n")
        return [entry for entry in map(_entry, lines) if entry]


def _entry(line: bytes) -> dict | None:
    try:
        entry = json.loads(line)
        return entry if isinstance(entry, dict) and time.localtime(entry["at"]) else None
    except (ValueError, KeyError, TypeError, OverflowError, OSError):
        return None  # empty, or cut off by a crash or a full disk


def show(entry: dict, width: int = 100, color: bool = False) -> str:
    """One entry as lines of text."""
    kind, text = plain(entry.get("kind", "")), plain(entry.get("text", ""))
    clock = time.strftime("%H:%M:%S", time.localtime(entry["at"]))
    if kind == "squad":
        return _paint(f"{clock}  The squad {text}", BOLD, color)
    head = f"{clock}  {plain(entry.get('key', '')):<9} {plain(entry.get('role', '')):<8}  "
    look = LOOKS.get(kind, DIM)
    if kind == "start":
        said = f"starts: {plain(entry.get('title', ''))} ({plain(entry.get('agent', ''))}, {plain(entry.get('level', ''))})"
    elif kind == "end":
        outcome, usd = plain(entry.get("outcome", "")), entry.get("usd")
        look = GREEN if outcome in GOOD else YELLOW
        said = ENDS.get(outcome, outcome) + (f", ${usd:.2f}" if isinstance(usd, (int, float)) else "") + (f": {text}" if text else "")
    elif kind == "missed":
        said = "some steps are missing here"
    else:
        said = f"{kind} {text}"
    lines = textwrap.wrap(said, max(width - len(head), 30), break_on_hyphens=False) or [""]
    return "\n" * (kind == "start") + "\n".join((head if not n else " " * len(head)) + _paint(line, look, color) for n, line in enumerate(lines))


def _paint(text: str, look: str, color: bool) -> str:
    return f"\x1b[{look}m{text}\x1b[0m" if color and look else text


def watch(data: Path, stop) -> int:
    """Show the feed until told to stop."""
    sys.stdout.reconfigure(errors="replace")
    color = sys.stdout.isatty() and "NO_COLOR" not in os.environ

    def say(text):
        print(text, flush=True)

    say(_paint("Watch only: the agents take their work from Jira, and nothing you type here reaches them. Ctrl-C closes this view.", DIM, color))
    earlier, tail = Tail(data / f"{NAME}.old"), Tail(data / NAME)
    at_work, first = set(), True
    try:
        while not stop.is_set():
            new = tail.read()
            if first:
                new = earlier.read() + new
                earlier.close()
            idle = first
            for n, entry in enumerate(new):
                kind, run = entry.get("kind"), str(entry.get("run"))
                if kind == "squad":
                    at_work.clear()  # whatever was at work before a restart isn't any more
                elif kind == "end":
                    at_work.discard(run)
                    idle = True
                else:
                    at_work.add(run)
                if not first or n >= len(new) - EARLIER:
                    say(show(entry, shutil.get_terminal_size().columns, color))
            if idle and not at_work:
                say(_paint(IDLE, DIM, color))
            first = False
            stop.wait(LOOK)
    except PermissionError:
        print("Only the squad's own user can read the feed, so run this as that user.")
        return 1
    except BrokenPipeError:  # whatever we were showing it in is gone
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    finally:
        tail.close()
    return 0
