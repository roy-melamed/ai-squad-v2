"""Containers. Nothing written by an agent ever runs outside one.

Three kinds, each with less trust than the last:
  prepare  network on,  runs the project's setup on code already in the base branch
  agent    network on,  file tools only, holds the agent's own key and nothing else
  test     network off, runs the agent's code, holds no keys at all

Every name starts with a mark made from this squad's data folder. A restarted squad
finds its own leftovers by name, and never touches those of another squad on the server.
"""

import contextlib
import hashlib
import os
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .config import Project
from .errors import Stopping, Unavailable

# Docker itself exits with 125 when a container can't start, and with 128 or more when something
# outside kills it. The tests may not use those numbers, so that neither passes for a failed test.
TEST = 'mkdir -p /work && cd /work && tar -xf - || exit 125; sh -c "$SQUAD_CMD"; code=$?; [ $code = 125 ] || [ $code -ge 128 ] && code=1; exit $code'
KEEP_OUTPUT = 2_000_000  # bytes
KEEP_IMAGES = 3
ASK_TWICE = 5  # seconds that a program gets to end by itself, two times
# After setup, remove the project's files and keep only what setup added, such as
# node_modules. Otherwise a file the agent deleted would still be there in the tests.
KEEP_ONLY_NEW = "; code=$?; tar -tf /base.tar | while IFS= read -r f; do [ -d \"$f\" ] || rm -f -- \"$f\"; done; exit $code"


@dataclass(frozen=True)
class Exit:
    code: int
    output: str
    seconds: float
    timed_out: bool = False


class Docker:
    def __init__(self, stop: threading.Event, data: Path, memory: str = "4g"):
        self.stop, self.memory = stop, memory
        self.mark = "squad-" + hashlib.sha256(str(data.resolve()).encode()).hexdigest()[:8]
        self._one_at_a_time = threading.Lock()

    def name(self, kind: str, what: str) -> str:
        return f"{self.mark}-{kind}-{what}".lower()

    def run(self, name: str, options: list[str], command: list[str], seconds: float,
            stdin=subprocess.DEVNULL, env: dict | None = None, cancel: threading.Event | None = None,
            watch=None, ask: str = "") -> Exit:
        """Run one container to its end, or remove it at the time limit or on shutdown.

        watch gets the output as it comes. It must not wait for anything, or the container waits too.
        ask is a signal that lets the program end by itself on a shutdown, and say so in its output.
        """
        self._docker("rm", "-f", name)  # a leftover from before a crash
        started = time.monotonic()
        process = subprocess.Popen(
            ["docker", "run", "--name", name, "--label", "ai-squad", "--memory", self.memory,
             "--cpu-shares", "512",  # half the usual weight, so whatever else runs on the server goes first
             "--pids-limit", "1024", "--security-opt", "no-new-privileges",
             "--log-driver", "none",  # or endless output would fill the server's disk
             *options, *command],
            stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env={**os.environ, **(env or {})})
        tail = bytearray()

        def read():
            while piece := process.stdout.read1(65536):
                tail.extend(piece)
                if len(tail) > 2 * KEEP_OUTPUT:
                    del tail[:-KEEP_OUTPUT]
                if watch:
                    with contextlib.suppress(Exception):  # nobody watching well is no reason to stop
                        watch(piece)
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        timed_out = stopped = False
        while process.poll() is None:
            stopped = self.stop.is_set() or bool(cancel and cancel.is_set())
            timed_out = time.monotonic() - started > seconds
            if stopped or timed_out:
                if stopped and ask:
                    self._ask(process, name, ask)
                self._end(process, name)
                break
            time.sleep(0.05)
        if process.returncode and process.returncode >= 128 and not timed_out:
            stopped = stopped or self.stop.wait(0.5)  # Ctrl-C reaches Docker too, sometimes before it reaches us
        reader.join(10)
        if not reader.is_alive():
            process.stdout.close()
        output = bytes(tail[-KEEP_OUTPUT:]).decode("utf-8", "replace")
        if stopped:
            raise Stopping(output)
        if process.returncode == 125 and not timed_out:
            raise Unavailable(f"the container could not start: {output.strip()[-300:]}")
        return Exit(process.returncode, output, time.monotonic() - started, timed_out)

    def _ask(self, process, name: str, signal: str) -> None:
        """The second time is for a program that wasn't ready to listen yet."""
        with contextlib.suppress(Unavailable):
            for _ in range(2):
                self._docker("kill", "--signal", signal, name)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(ASK_TWICE)
                    return

    def _end(self, process, name: str) -> None:
        """Remove the container until it stays gone. A stop can arrive just before the container exists."""
        with contextlib.suppress(Unavailable):
            for _ in range(30):
                self._docker("rm", "-f", name)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(1)
                    return
        process.kill()  # Docker hangs, or is still fetching the image
        process.wait()
        with contextlib.suppress(Unavailable):
            self._docker("rm", "-f", name)

    def clear(self) -> None:
        """Remove what a crash left running. Only for the one process that holds the data folder."""
        for left in self._docker("ps", "-aq", "--filter", f"name=^/?{self.mark}-").split():
            self._docker("rm", "-f", left)

    @staticmethod
    def _docker(*args: str, must: bool = False) -> str:
        try:
            done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=300)
        except subprocess.TimeoutExpired:
            raise Unavailable(f"docker {args[0]} gave no answer for 5 minutes") from None
        if must and done.returncode:
            raise Unavailable(f"docker {args[0]} failed: {done.stderr.strip()[-300:]}")
        return done.stdout

    # The project's tests

    def prepare(self, project: Project, base_sha: str, files: Path, cancel=None) -> str:
        """An image with the project's dependencies installed, reused for the same base commit."""
        recipe = hashlib.sha256(f"{project.image}\n{project.setup}".encode()).hexdigest()[:8]
        name = self.name("env", project.key)
        image = f"{name}:{base_sha[:12]}-{recipe}"
        if self._docker("images", "-q", image).strip():
            return image
        script = "cat > /base.tar && mkdir -p /work && cd /work && tar -xf /base.tar || exit 125; " \
                 '( sh -c "$SQUAD_CMD" )' + KEEP_ONLY_NEW
        with self._one_at_a_time, _tar(files) as data:
            return self._prepare(project, name, image, script, data, cancel)

    def _prepare(self, project, name, image, script, data, cancel) -> str:
        done = self.run(name, ["-i", "-e", "SQUAD_CMD"], [project.image, "sh", "-c", script], 30 * 60, data,
                        {"SQUAD_CMD": project.setup}, cancel)
        try:
            if done.code or done.timed_out:  # a package site may be down, so this proves nothing yet
                raise Unavailable(f"the project's setup command failed "
                                  f"({'too slow' if done.timed_out else f'exit code {done.code}'}): {done.output.strip()[-300:]}")
            self._docker("commit", name, image, must=True)
        finally:
            self._docker("rm", "-f", name)
        for old in self._docker("images", name, "--format", "{{.Repository}}:{{.Tag}}").split()[KEEP_IMAGES:]:  # newest first
            self._docker("rmi", old)
        return image

    def test(self, image: str, project: Project, files: Path, name: str, seconds: float, cancel=None) -> Exit:
        """Run the project's tests on exactly these files, with no network and no keys."""
        with _tar(files) as data:
            done = self.run(self.name("test", name),
                            ["-i", "--rm", "--network", "none", "--cap-drop", "ALL", "-e", "SQUAD_CMD"],
                            [image, "sh", "-c", TEST], seconds, data,
                            {"SQUAD_CMD": project.test}, cancel)
        if done.code >= 128 and not done.timed_out:
            raise Unavailable(f"something outside the squad stopped the tests (exit code {done.code})")
        return done


def _tar(folder: Path):
    data = tempfile.TemporaryFile()
    subprocess.run(["tar", "-c", "--owner=0", "--group=0", "-C", str(folder), "."], stdout=data, check=True)
    data.seek(0)
    return data
