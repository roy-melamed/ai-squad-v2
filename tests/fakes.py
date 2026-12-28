"""Stand-ins for Jira, GitHub, the agents and the containers.

Jira and GitHub are real HTTP servers on this machine, and GitHub serves real git,
so the service's own network code and git commands are what gets tested. Rules
that have caused trouble before are copied from the official documentation.
"""

import base64
import json
import os
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from squad.agents import Outcome, Result
from squad.errors import Stopping, Unavailable
from squad.sandbox import Exit, Shown

ROY, STRANGER, BOT = "acc-roy", "acc-stranger", "acc-bot"
GIT = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": "/dev/null"}


def git(folder, *args):
    return subprocess.run(["git", *args], cwd=folder, env=GIT, check=True, capture_output=True, text=True).stdout.strip()


class Server:
    """An HTTP server with a list of requests and a way to make requests fail."""

    def __init__(self):
        self.requests, self.failures = [], []
        self.no_media = False  # Jira refuses comments that show pictures
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _handle(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.requests.append((self.command, self.path))
                # A failure is (method, pattern, status, "before" or "after"). "after" does the work, then loses the answer.
                failure = next((f for f in outer.failures if f[0] == self.command and re.search(f[1], self.path)), None)
                if failure and failure[3] == "cut":
                    self.send_response(200)
                    self.send_header("Content-Length", "500")
                    self.end_headers()
                    self.wfile.write(b'[{"half')
                    self.close_connection = True
                    return None
                if failure and failure[3] == "before":
                    return self._send(failure[2], b"{}")
                status, answer, kind = outer.answer(self, body)
                if failure:
                    return self._send(failure[2], b"{}")
                self._send(status, answer if isinstance(answer, bytes) else json.dumps(answer).encode(), kind)

            def _send(self, status, data, kind="application/json"):
                self.send_response(status)
                self.send_header("Content-Type" if status != 303 else "Location", kind)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = _handle

        class Quiet(ThreadingHTTPServer):
            def handle_error(self, *args):
                pass

        self.http = Quiet(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def fail(self, method, pattern, status=503, when="before"):
        self.failures.append((method, pattern, status, when))

    def close(self):
        self.http.shutdown()
        self.http.server_close()


class FakeJira(Server):
    def __init__(self):
        super().__init__()
        self.issues, self.search_lag, self._id, self.dead_key = {}, [], 100, False
        self.read_only, self.rights = False, {"BROWSE_PROJECTS", "EDIT_ISSUES", "ADD_COMMENTS", "EDIT_OWN_COMMENTS",
                                              "TRANSITION_ISSUES", "ASSIGN_ISSUES", "ASSIGNABLE_USER", "CREATE_ATTACHMENTS"}
        self.over = {"Done", "Deployed to Production"}  # what Jira itself counts as finished
        self.categories = {}  # only for a status in an unusual category
        self.board = ["To Do", "In Progress", "Code Review", "In Review", "Evidence Review", "Approved", "Done"]

    def _next(self):
        self._id += 1
        return str(self._id)

    def _now(self):
        """Every change is a second later than the one before."""
        return time.strftime("%Y-%m-%dT%H:%M:%S.000+0200", time.gmtime(1_800_000_000 + int(self._next())))

    def add(self, key, title, text, by=ROY, person=None, parent=None, epic=False):
        body = {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]}
        self.issues[key] = {"summary": title, "description": body, "labels": [], "creator": {"accountId": by},
                            "comments": [], "changelog": [], "attachment": [], "created": self._now(), "updated": self._now(),
                            "status": self.status(self.board[0]), "assignee": person and {"accountId": person},
                            "issuetype": {"hierarchyLevel": int(epic)}, "parent": {"key": parent} if parent else None}

    def _log(self, key, by, field, old, new):
        self.issues[key]["updated"] = self._now()
        self.issues[key]["changelog"].append({
            "id": self._next(), "author": {"accountId": by}, "created": self.issues[key]["updated"],
            "items": [{"field": field, "fromString": old, "toString": new, "from": old, "to": new}]})

    def move(self, key, status, by=ROY):
        self._log(key, by, "status", self.issues[key]["status"]["name"], status)
        self.issues[key]["status"] = self.status(status)

    def status(self, name):
        return {"name": name, "statusCategory": {"key": self.categories.get(name) or (
            "done" if name in self.over else "new" if name == self.board[0] else "indeterminate")}}

    def assign(self, key, person, by=ROY):
        self._log(key, by, "assignee", (self.issues[key]["assignee"] or {}).get("accountId"), person)
        self.issues[key]["assignee"] = {"accountId": person}

    def at(self, key):
        """Where people see the ticket: its status, and whose turn it is."""
        issue = self.issues[key]
        return issue["status"]["name"], (issue["assignee"] or {}).get("accountId")

    def set_labels(self, key, labels, by):
        issue = self.issues[key]
        self._log(key, by, "labels", " ".join(issue["labels"]), " ".join(labels))
        issue["labels"] = labels

    def label(self, key, by=ROY, name="squad-ready"):
        self.set_labels(key, self.issues[key]["labels"] + [name], by)

    def edit(self, key, by, title):
        self._log(key, by, "summary", self.issues[key]["summary"], title)
        self.issues[key]["summary"] = title

    def comment(self, key, by, text):
        body = {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]}
        comment = {"id": self._next(), "author": {"accountId": by}, "updateAuthor": {"accountId": by}, "body": body}
        self.issues[key]["comments"].append(comment)
        self.issues[key]["updated"] = self._now()
        return comment

    def answer(self, request, body):
        assert request.headers["Authorization"] == "Basic " + base64.b64encode(b"bot@example.com:jira-token-1234").decode()
        parts = urlsplit(request.path)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        path = unquote(parts.path).removeprefix("/rest/api/3/")
        ok = "application/json"
        if path.endswith("/attachments"):
            assert request.headers["X-Atlassian-Token"] == "no-check"
            name = re.search(rb'filename="([^"]+)"', body)[1].decode()
            content = body.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n--", 1)[0]
            one = {"id": self._next(), "filename": name, "author": {"accountId": BOT}, "is": content.decode("latin-1")}
            self.issues[path.split("/")[1]]["attachment"].append(one)
            return 200, [one], ok
        if path.startswith("attachment/content/"):
            return 303, {}, f"https://media.example/file/{int(path.split('/')[-1]):08d}-0000-4000-8000-000000000000/binary?token=x"
        data = json.loads(body) if body else {}
        if self.read_only and request.command != "GET":  # a key without the scope, for any ticket, real or not
            return 401, {"code": 401, "message": "Unauthorized; scope does not match"}, ok
        if path == "mypermissions":
            return 200, {"permissions": {n: {"havePermission": n in self.rights} for n in query["permissions"].split(",")}}, ok
        if path == "myself":
            return (401, {}, ok) if self.dead_key else (200, {"accountId": BOT, "displayName": "Agents"}, ok)
        if path == "search/jql" and self.dead_key:  # Jira really answers this way: JRACLOUD-97088
            return 200, {"issues": [], "isLast": True}, ok
        if path == "search":
            return 410, {"errorMessages": ["removed, use /rest/api/3/search/jql"]}, ok
        if path == "search/jql":
            if parent := re.match(r'parent = "([^"]+)"', query["jql"]):
                hits = [k for k, i in self.issues.items() if (i["parent"] or {}).get("key") == parent[1]]
            else:
                projects = re.findall(r'"([^"]+)"', query["jql"].split(")")[0])
                label, person = re.search(r'labels = "([^"]+)" OR assignee = "([^"]+)"', query["jql"]).groups()
                hits = [k for k, i in self.issues.items() if k.split("-")[0] in projects
                        and (label in i["labels"] or (i["assignee"] or {}).get("accountId") == person)]
            hits += [k for k in self.search_lag if k not in hits]
            start, size = int(query.get("nextPageToken", 0)), 2  # tiny pages, so paging is always exercised
            page = {"issues": [{"key": k, "fields": {f: self.issues[k][f] for f in query["fields"].split(",")}}
                               for k in hits[start:start + size]], "isLast": start + size >= len(hits)}
            return 200, page | ({} if page["isLast"] else {"nextPageToken": str(start + size)}), ok
        _, key, *rest = path.split("/")
        if path.startswith("project/"):
            return 200, [{"name": "Task", "statuses": [self.status(name) for name in self.board]}], ok
        issue = self.issues.get(key)
        if not issue:
            return 404, {}, ok
        if not rest and request.command == "GET":
            moves = [{"id": str(n), "name": f"go {n}", "to": {"name": name}, "isAvailable": True}
                     for n, name in enumerate(self.board, 11)]
            return 200, {"key": key, "fields": {f: issue[f] for f in query["fields"].split(",")}} | (
                {"transitions": moves} if query.get("expand") == "transitions" else {}), ok
        if rest == ["transitions"]:
            self.move(key, self.board[int(data["transition"]["id"]) - 11], BOT)
            return 204, b"", ok
        if rest == ["assignee"]:
            self.assign(key, data["accountId"], BOT)
            return 204, b"", ok
        if not rest:
            labels = list(issue["labels"])
            for change in data["update"]["labels"]:
                if "remove" in change:
                    labels = [label for label in labels if label != change["remove"]]
                elif change["add"] not in labels:
                    labels.append(change["add"])
            self.set_labels(key, labels, BOT)
            return 204, b"", ok
        if rest == ["changelog"]:
            start = int(query["startAt"])
            page = issue["changelog"][start:start + 2]
            return 200, {"values": page, "isLast": start + 2 >= len(issue["changelog"])}, ok
        if rest == ["comment"] and request.command == "GET":
            return 200, {"comments": list(reversed(issue["comments"]))}, ok
        if rest == ["comment"]:
            comment = self.comment(key, BOT, "")
            comment["body"] = data["body"]
            return 201, comment, ok
        if self.no_media and "mediaSingle" in json.dumps(data):
            return 400, {"errorMessages": ["INVALID_INPUT"]}, ok
        comment = next((c for c in issue["comments"] if c["id"] == rest[1]), None)
        if not comment:
            return 404, {}, ok
        comment["body"] = data["body"]
        return 200, comment, ok


class FakeGitHub(Server):
    """Pull requests as JSON, and git over HTTP through git's own server program."""

    def __init__(self, folder: Path, files: dict[str, str]):
        super().__init__()
        self.root, self.pulls, self.app = folder, [], None
        self.checks = "clean"  # what GitHub says about a pull request into another branch than stage
        self.listed = False  # our app may merge where others can't: GitHub calls that blocked all the same
        self.reviews, self.strict = [], False  # strict: merge only what a review approved and what holds all of the base
        seed = folder / "seed"
        seed.mkdir(parents=True)
        git(seed, "init", "-q", "-b", "stage")
        for name, text in files.items():
            (seed / name).parent.mkdir(parents=True, exist_ok=True)
            (seed / name).write_text(text)
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "start")
        self.bare = folder / "roy" / "demo.git"
        git(folder, "clone", "-q", "--bare", str(seed), str(self.bare))
        git(self.bare, "config", "http.receivepack", "true")

    def branches(self):
        return git(self.bare, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()

    def show(self, branch, path):
        return git(self.bare, "show", f"{branch}:{path}")

    def answer(self, request, body):
        parts = urlsplit(request.path)
        if ".git/" in parts.path:
            return self._git(request, parts, body)
        ok = "application/json"
        if self.app and (parts.path.endswith("/installation") or parts.path.startswith("/app/")):
            return self.app(request, parts.path, body)
        review = parts.path.endswith("/reviews")
        assert request.headers["Authorization"] == f"Bearer {'review' if review else 'github'}-token-1234"
        path = parts.path.removeprefix("/repos/roy/demo/")
        if path == "pulls" and request.command == "GET":
            branch = parse_qs(parts.query)["head"][0].removeprefix("roy:")
            return 200, [p for p in self.pulls if p["head"] == branch], ok
        if path == "pulls":
            data = json.loads(body)
            if data["head"] not in self.branches() or any(p["head"] == data["head"] for p in self.pulls):
                return 422, {"message": "Validation Failed"}, ok
            number = len(self.pulls) + 1
            self.pulls.append(data | {"number": number, "state": "open", "merged": False, "mergeable_state": "clean",
                                      "html_url": f"https://github.example/roy/demo/pull/{number}"})
            return 201, self.pulls[-1], ok
        pull = self.pulls[int(path.split("/")[1]) - 1]
        now = pull | {"head": {"sha": git(self.bare, "rev-parse", pull["head"])}, "base": {"ref": pull["base"]}}
        if review:
            mine = [r for r in self.reviews if r["pull"] == pull["number"]]
            if request.command == "GET":
                return 200, mine, ok
            data = json.loads(body)
            state = {"APPROVE": "APPROVED", "REQUEST_CHANGES": "CHANGES_REQUESTED"}[data["event"]]
            self.reviews.append(data | {"id": len(self.reviews) + 1, "pull": pull["number"], "state": state})
            return 200, self.reviews[-1], ok
        if self.strict and pull["state"] == "open":
            last = next((r for r in reversed(self.reviews) if r["pull"] == pull["number"]), {})
            behind = git(self.bare, "rev-list", "--count", f"{pull['head']}..{pull['base']}") != "0"
            pull["mergeable_state"] = now["mergeable_state"] = "behind" if behind else self.checks if pull["base"] != "stage" else "clean" \
                if (last.get("state"), last.get("commit_id")) == ("APPROVED", now["head"]["sha"]) else "blocked"
        if path.endswith("/merge"):
            data = json.loads(body)
            if pull["mergeable_state"] not in ("clean", "unstable", "has_hooks") and not (self.listed and pull["base"] != "stage"):
                return 405, {"message": "Pull Request is not mergeable"}, ok
            if data["sha"] != now["head"]["sha"]:
                return 409, {"message": "Head branch was modified. Review and try the merge again."}, ok
            pull |= {"state": "closed", "merged": True}
            if pull["base"] != "stage":  # as GitHub does it, with a commit that only this branch has
                tree, base = git(self.bare, "rev-parse", f"{data['sha']}^{{tree}}"), git(self.bare, "rev-parse", pull["base"])
                git(self.bare, "update-ref", f"refs/heads/{pull['base']}",
                    git(self.bare, "commit-tree", tree, "-p", base, "-p", data["sha"], "-m", "Merge"))
            elif self.strict:  # it holds all of the base, so moving the base there is the merge
                git(self.bare, "update-ref", f"refs/heads/{pull['base']}", data["sha"])
            return 200, {"merged": True}, ok
        if request.command == "PATCH":
            pull |= json.loads(body)
        return 200, now, ok

    def _git(self, request, parts, body):
        expected = "Basic " + base64.b64encode(b"x-access-token:github-token-1234").decode()
        if request.headers["Authorization"] != expected:
            return 401, {}, "application/json"
        done = subprocess.run(["git", "http-backend"], input=body, capture_output=True, env={
            **GIT, "GIT_PROJECT_ROOT": str(self.root), "GIT_HTTP_EXPORT_ALL": "1", "REMOTE_USER": "bot",
            "PATH_INFO": unquote(parts.path), "QUERY_STRING": parts.query, "REQUEST_METHOD": request.command,
            "CONTENT_TYPE": request.headers.get("Content-Type", ""), "CONTENT_LENGTH": str(len(body)),
            "HTTP_CONTENT_ENCODING": request.headers.get("Content-Encoding", ""),
            "GIT_PROTOCOL": request.headers.get("Git-Protocol", "")})
        head, _, data = done.stdout.partition(b"\r\n\r\n")
        fields = dict(line.split(": ", 1) for line in head.decode().split("\r\n") if ": " in line)
        return int(fields.get("Status", "200").split()[0]), data, fields.get("Content-Type", "text/plain")


class ScriptedAgent:
    """Plays a list of moves, one per call. A move writes files and returns a Result, or raises."""

    def __init__(self, name, *moves):
        self.name, self.moves, self.tasks = name, list(moves), []

    def run(self, task, cancel):
        self.tasks.append(task)
        assert not (task.folder / ".git").exists(), "the agent must never see git's own files"
        move = self.moves.pop(0) if len(self.moves) > 1 else self.moves[0]
        return move(task, cancel)


def writes(files: dict[str, str], cost=0.25, **more):
    def move(task, cancel):
        for name, text in files.items():
            (task.folder / name).parent.mkdir(parents=True, exist_ok=True)
            (task.folder / name).write_text(text)
        return Result(Outcome.DONE, "Did what the ticket asks.", "Run it and look.", cost_usd=cost, **more)
    return move


def says(good, text="I read all of it.", cost=0.1):
    """A reviewing agent's answer."""
    def move(task, cancel):
        assert task.review
        return Result(Outcome.DONE, text, cost_usd=cost, approved=good)
    return move


def tours(*steps, cost=0.05):
    """An agent's plan for the browser."""
    def move(task, cancel):
        assert task.tour and not task.review
        return Result(Outcome.DONE, "steps", cost_usd=cost, tour=steps or ({"do": "open", "on": "/"}, {"do": "picture", "text": "It adds"}))
    return move


def nothing_to_show(task, cancel):
    """An agent that finds neither a page nor an API call to try."""
    assert task.tour
    return Result(Outcome.DONE, "steps", cost_usd=0.05, tour=())


def ends(outcome, text="", cost=0.0, **more):
    return lambda task, cancel: Result(outcome, text or outcome.value, cost_usd=cost, **more)


class LocalSandbox:
    """Runs the test command in a temporary folder. For the test suite only: it isolates nothing."""

    def __init__(self):
        self.tests_run, self.down = 0, False
        self.shows, self.shown = [], []  # what the browser was asked, and what it answers. A picture for each step called that, otherwise

    def prepare(self, project, base_sha, files, cancel=None):
        if self.down:
            raise Unavailable("the container could not start: no daemon")
        return "local"

    def show(self, image, project, files, name, steps, browser, seconds, cancel=None):
        self.shows.append((steps, sorted(file.name for file in files.iterdir())))
        return self.shown.pop(0) if self.shown else Shown(True, pictures=tuple(
            (step["text"], b"\xff\xd8" + step["text"].encode(), "words on the page") for step in steps if step["do"] == "picture"),
            calls=tuple({"request": step["on"], "headers": [], "body": step.get("body", ""), "status": 200, "location": "",
                         "answer": '{"result": 3}', "length": 13} for step in steps if step["do"] == "call"))

    def test(self, image, project, files, name, seconds, cancel=None):
        if cancel and cancel.is_set():
            raise Stopping()
        self.tests_run += 1
        started = time.monotonic()
        try:
            done = subprocess.run(["sh", "-c", project.test], cwd=files, capture_output=True, text=True, timeout=seconds,
                                  env={"PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"})
        except subprocess.TimeoutExpired:
            return Exit(-9, "", seconds, True)
        return Exit(done.returncode, done.stdout + done.stderr, time.monotonic() - started)


def shows(error="", started=True):
    return Shown(started, error, shows="Oops")


class Clock:
    """Time that moves only when a test says so."""

    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now

    def forward(self, seconds):
        self.now += seconds
