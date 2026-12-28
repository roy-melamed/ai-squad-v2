"""Git, kept away from the agent.

The agent gets plain files. The .git directory stays here, because git runs
hooks and helper programs named in its own settings, and an agent that could
write those could run code as this service.
"""

import base64
import fcntl
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .errors import NeedsPerson, Unavailable


@dataclass(frozen=True)
class Change:
    kind: str   # A added, M modified, D deleted, T type changed
    path: str
    mode: str   # file mode after the change


class Repo:
    def __init__(self, folder: Path, url: str, key, base: str):
        self.git_dir, self.url, self._key, self.base = folder, url, key, base

    def _git(self, *args: str, online: bool = False, work: Path | None = None, index: str = "", text: str = "",
             fine: tuple[int, ...] = (0,)):
        env = {"PATH": os.environ["PATH"], "HOME": "/nonexistent", "GIT_DIR": str(self.git_dir),
               "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
               "GIT_AUTHOR_NAME": "AI squad", "GIT_AUTHOR_EMAIL": "ai-squad@users.noreply.github.com",
               "GIT_COMMITTER_NAME": "AI squad", "GIT_COMMITTER_EMAIL": "ai-squad@users.noreply.github.com"}
        env |= {k: v for k, v in os.environ.items() if k.lower() in ("https_proxy", "no_proxy", "git_ssl_cainfo")}
        if work:
            env["GIT_WORK_TREE"] = str(work)
        if index:
            env["GIT_INDEX_FILE"] = index
        if online:  # through the environment, so the key never shows in the process list
            pair = base64.b64encode(f"x-access-token:{self._key()}".encode()).decode()
            env |= {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"http.{self.url}.extraHeader",
                    "GIT_CONFIG_VALUE_0": f"Authorization: Basic {pair}"}
        try:
            done = subprocess.run(["git", *args], env=env, input=text.encode(), capture_output=True, timeout=300,
                                  cwd=work or self.git_dir.parent)
        except subprocess.TimeoutExpired:
            raise Unavailable(f"git {args[0]} took more than 5 minutes") from None
        if done.returncode not in fine:
            message = done.stderr.decode("utf-8", "replace").strip()[-300:]
            if "remote rejected" in message:
                raise NeedsPerson(f"GitHub refused the branch: {message}")
            raise Unavailable(f"git {args[0]} failed: {message}")
        return done.stdout.decode("utf-8", "surrogateescape")

    def fetch(self, branch: str = "") -> str:
        """Bring a branch up to date, normally the base, and return its commit."""
        branch = branch or self.base
        self.git_dir.parent.mkdir(parents=True, exist_ok=True)
        with open(f"{self.git_dir}.lock", "w") as lock:  # one worker at a time, across processes
            fcntl.flock(lock, fcntl.LOCK_EX)
            rules = self.git_dir / "info" / "attributes"
            if not rules.exists():
                self._git("init", "--quiet", "--bare", str(self.git_dir))
                rules.parent.mkdir(exist_ok=True)
                # Keep files byte for byte. A project's own rules could otherwise rewrite line endings.
                rules.write_text("* -text -filter -ident -working-tree-encoding\n")
            self._git("fetch", "--quiet", "--no-tags", self.url, f"+refs/heads/{branch}:refs/heads/{branch}",
                      online=True)
            return self._git("rev-parse", f"refs/heads/{branch}").strip()

    def export(self, commit: str, folder: Path) -> Path:
        """Write the files of a commit into a new, empty folder."""
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
        with tempfile.TemporaryDirectory() as scratch:
            index = f"{scratch}/index"
            self._git("read-tree", commit, index=index)
            self._git("checkout-index", "--all", f"--prefix={folder}/", index=index, work=folder)
        return folder

    def commit(self, folder: Path, parent: str, message: str) -> tuple[str, str, list[str]]:
        """Record the folder as one commit on top of parent. Returns (commit, tree, files left out by .gitignore)."""
        for _, folders, files in os.walk(folder):
            if any(name.lower() == ".git" for name in folders + files):
                raise NeedsPerson("the change contains a .git folder, which could run commands on this machine")
        with tempfile.TemporaryDirectory() as scratch:
            index = f"{scratch}/index"
            self._git("read-tree", parent, index=index)
            self._git("add", "--all", ".", index=index, work=folder)
            tree = self._git("write-tree", index=index).strip()
            left_out = self._git("ls-files", "-z", "--others", "--ignored", "--exclude-standard", index=index, work=folder)
        return self._git("commit-tree", tree, "-p", parent, text=message).strip(), tree, left_out.split("\0")[:-1]

    def has(self, commit: str, other: str) -> bool:
        """Whether other is part of what led to commit."""
        try:
            return self.common(commit, other) == other
        except Unavailable:  # it was never fetched, so it isn't
            return False

    def common(self, one: str, other: str) -> str:
        """The newest commit that both build on."""
        return self._git("merge-base", one, other).strip()

    def merge(self, commit: str, other: str, message: str) -> str | None:
        """Bring other into commit, as a new commit. None if they conflict, and commit itself if it has other already."""
        if self.common(commit, other) == other:
            return commit
        # Exit code 1 means a conflict. Then the files in question follow the tree, one on each line.
        tree, *conflicts = self._git("merge-tree", "--write-tree", "--no-messages", "--name-only", commit, other,
                                     fine=(0, 1)).split()
        if conflicts:
            return None
        return self._git("commit-tree", tree, "-p", commit, "-p", other, text=message).strip()

    def tree(self, commit: str) -> str:
        return self._git("rev-parse", f"{commit}^{{tree}}").strip()

    def changes(self, old: str, new: str) -> list[Change]:
        raw = self._git("diff-tree", "-r", "-z", "--raw", "--no-renames", old, new).split("\0")[:-1]
        found = []
        for info, path in zip(raw[::2], raw[1::2]):
            _, mode, _, _, kind = info.split()
            found.append(Change(kind[0], path, mode))
        return found

    def patch(self, old: str, new: str) -> str:
        return self._git("diff-tree", "-p", "--text", "--no-renames", old, new)

    def push(self, commit: str, branch: str, after: str | None = None) -> None:
        """Create the branch, or move it on from the commit we left there. Notices that an earlier try already did."""
        there = self._git("ls-remote", self.url, f"refs/heads/{branch}", online=True).split()
        if there and there[0] == commit:
            return
        if there and there[0] != after:
            raise NeedsPerson(f"a different branch called {branch} already exists on GitHub")
        self._git("push", "--quiet", self.url, f"{commit}:refs/heads/{branch}", online=True)
