"""A live feed of what the agents do, for a person to watch. Nothing depends on it.

An agent's output is passed on without waiting for anything here, and a thread of its own
turns it into short entries in one file. So a full disk, a hung one or output that nobody
understands costs entries of the feed, and never the agent's run.

What an agent says gets in, and the names of the files it touches. What is in those files
doesn't, and the squad's own keys are taken out.
"""

import json
import logging
import os
import queue
import re
import threading
import time
from pathlib import Path

log = logging.getLogger("squad")

NAME = "feed.jsonl"          # in the data folder. What came before it is in feed.jsonl.old
KEEP = 2_000_000             # bytes in each of the two
LONGEST = 1500               # characters of one entry
LINE = 4_000_000             # bytes of one line of output. A longer one is left out
PIECES = 256                 # pieces of output, up to 64 kB each, that may wait. More are left out
PATIENCE = 1.0               # seconds that the end of a run may wait for the disk, twice at most
# Keys of others that may stand in a project's files. The squad's own are known exactly.
TOKENS = re.compile(r"\b(?:sk-[\w-]{20,}|gh[a-z]_\w{20,}|github_pat_\w{20,}|xox[a-z]-[\w-]{10,}|ATATT[\w=-]{20,}|AKIA[0-9A-Z]{16})")


def plain(text: str, keys=()) -> str:
    """One line of harmless text: nothing a terminal would obey, and no keys."""
    text = "".join(c if c.isprintable() else " " if c.isspace() else "" for c in str(text))
    text = " ".join(text.split())
    for key in keys:  # after the invisible characters are gone, because one of those could hide a key
        text = text.replace(key, "[key]")
    return TOKENS.sub("[key]", text)


class Feed:
    def __init__(self, folder: Path):
        self.path = folder / NAME
        self._lock = threading.Lock()
        self._torn = True  # the last line may be half written, after a crash or on a full disk

    def follow(self, keys, **about) -> "Live":
        """Show one run of an agent. keys() lists what must never be shown."""
        return Live(self, keys, about)

    def write(self, **entry) -> bool:
        line = json.dumps({"at": round(time.time(), 1), **entry}).encode() + b"\n"
        with self._lock:
            try:
                if self.path.exists() and self.path.stat().st_size + len(line) >= KEEP:
                    self.path.replace(f"{self.path}.old")
                file = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    whole = b"\n" * self._torn + line
                    self._torn = True
                    self._torn = os.write(file, whole) < len(whole)
                finally:
                    os.close(file)
            except OSError:
                return False
            return not self._torn


class Live:
    """One run of an agent, as it happens."""

    def __init__(self, feed: Feed, keys, about: dict):
        self._feed, self._about, self._keys = feed, about, None
        self._todo, self._over, self._missed = queue.Queue(PIECES), False, False
        try:
            self._keys = sorted({line.strip() for key in keys() for line in key.splitlines() if len(line.strip()) >= 8}, key=len, reverse=True)
            self._thread = threading.Thread(target=self._work, daemon=True)
            self._thread.start()
        except Exception as error:  # without the keys it can't take them out, so it shows nothing
            log.warning("this run can't be watched: %s", type(error).__name__)  # its text could quote a key
            self._over = True

    def __call__(self, steps):
        """Where a connector sends the agent's output, in pieces of any size.

        steps(line) turns one line of it into (kind, text) pairs: "says" and a sentence, "reads" and a file.
        """
        return lambda piece: self._put((steps, piece))

    def end(self, outcome: str, text: str = "", usd: float | None = None) -> None:
        """The run is over. Waits a moment for what is still on its way, but never long."""
        if self._over:
            return
        self._last = {"kind": "end", "outcome": outcome, "text": text, "usd": usd}
        try:
            self._todo.put(None, timeout=PATIENCE)
        except queue.Full:  # it comes to its last entry by itself, if the disk ever answers
            pass
        self._over = True
        self._thread.join(PATIENCE)

    def _put(self, item) -> None:
        if self._over:
            return
        try:
            self._todo.put_nowait(item)
        except queue.Full:
            self._missed = True

    def _work(self) -> None:
        try:
            self._follow()
        except Exception as error:  # a fault in this file. The run goes on, unseen
            log.warning("this run can't be watched any more: %s", type(error).__name__)

    def _follow(self) -> None:
        self._write(kind="start")
        rest = bytearray()
        while True:
            try:
                item = self._todo.get(timeout=1)
            except queue.Empty:
                if not self._over:
                    continue
                item = None
            if item is None:
                return self._write(**self._last)
            steps, piece = item
            rest += piece
            *lines, rest = rest.split(b"\n") if b"\n" in piece else (rest,)
            if len(rest) > LINE:
                rest, self._missed = bytearray(), True
            for line in lines:
                self._show(steps, line)

    def _show(self, steps, line: bytes) -> None:
        try:
            found = [(str(kind), str(text)) for kind, text in steps(line.decode("utf-8", "replace"))]
        except Exception:  # a warning, a line with a part missing, or a format we don't know
            return
        for kind, text in found:
            self._write(kind=kind, text=text)

    def _write(self, **entry) -> None:
        if self._missed:
            self._missed = not self._feed.write(**self._clean(self._about), kind="missed")
        self._missed |= not self._feed.write(**self._clean(self._about | entry))

    def _clean(self, entry: dict) -> dict:
        texts = {name: plain(value, self._keys) for name, value in entry.items() if isinstance(value, str)}
        return entry | {name: text if len(text) <= LONGEST else text[:LONGEST] + " ..." for name, text in texts.items()}
