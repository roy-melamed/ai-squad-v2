"""Opt-in publication of one trusted local repair package to a new stage PR."""

import base64
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha1, sha256
from http.client import HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from urllib.parse import urlencode

from .command_worker import _checkout, _directory, _git
from .dispatch import digest
from .integration import _NotFound, _id, _require, _sha
from .workers import _decode
from .reviewer import app_token
from .integration import _token_request


_ERRORS = (ValueError, OSError, TypeError, AttributeError, LookupError, HTTPException,
           subprocess.SubprocessError)
_JOB = {"id", "project", "outcome", "criterion", "revision", "worker", "action", "packet"}


def _hash(kind, raw):
    return sha1(f"{kind} {len(raw)}\0".encode() + raw).hexdigest()


def _path(value):
    return isinstance(value, str) and all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part)
                                          for part in value.split("/"))


def _read_private(path, limit):
    path = Path(path)
    _require(path.is_absolute() and path.resolve(strict=True) == path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                 and info.st_nlink == 1 and not info.st_mode & 0o077 and info.st_size <= limit)
        raw = stream.read(limit + 1)
    _require(len(raw) <= limit)
    return raw


def _transport(method, path, credential, body=None, *, expected):
    _require(method in ("GET", "POST"))
    raw = _read_private(credential, 8192)
    _require(sha256(raw).hexdigest() == expected)
    token = _decode(raw)["token"]
    _require(re.fullmatch(r"[A-Za-z0-9_.-]+", token))
    connection = HTTPSConnection("api.github.com", timeout=5)
    try:
        connection.request(method, path, body=None if body is None else json.dumps(body), headers={
            "Authorization": "Bearer " + token, "Content-Type": "application/json",
            "Accept": "application/vnd.github+json", "User-Agent": "ai-squad-v2",
            "Cache-Control": "no-cache",
        })
        response = connection.getresponse()
        _require(response.status == (200 if method == "GET" else 201) and not response.getheader("Link"))
        raw = response.read(1_000_001)
        _require(len(raw) <= 1_000_000)
        return _decode(raw)
    finally:
        connection.close()


class Publisher:
    """Publish only a reserved local repair with independently verified authority."""

    def __init__(self, github, engine, policy, permitted, *, request=None):
        self.github, self.engine, self.policy = github, deepcopy(engine), deepcopy(policy)
        self.permitted = permitted
        self.request = request if request is not None else self._request
        p = github.policy
        fields = {"author", "credential", "credential_sha256", "checkouts", "scanner", "routes"}
        self.token = None
        _require(set(policy) in (fields, fields | {"app_identity"})
                 and p["branch"] == "stage" and not p.get("comment_reviewers")
                 and all(engine[k] == p[k] for k in ("project", "repository", "generation"))
                 and _id(policy["author"]) not in p["reviewers"].values()
                 and Path(policy["credential"]).is_absolute()
                 and re.fullmatch(r"[0-9a-f]{64}", policy["credential_sha256"])
                 and Path(policy["credential"]).resolve() != Path(p["credential"]).resolve()
                 and set(policy["scanner"]) == {"path", "sha256"}
                 and re.fullmatch(r"[0-9a-f]{64}", policy["scanner"]["sha256"])
                 and isinstance(policy["routes"], dict) and policy["routes"])
        for key, route in policy["routes"].items():
            _require(key and key not in engine.get("diagnostics", [])
                     and set(route) == {"criterion", "base", "prefix", "worker", "principal", "paths", "max_bytes"}
                     and all(isinstance(route[k], str) and route[k].strip() for k in
                             ("criterion", "worker", "principal"))
                     and route["principal"] not in p["reviewers"]
                     and _sha(route["base"])
                     and re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-]+-", route["prefix"])
                     and type(route["max_bytes"]) is int and 0 < route["max_bytes"] <= 250_000
                     and isinstance(route["paths"], list) and 0 < len(route["paths"]) <= 40
                     and all(_path(path) for path in route["paths"])
                     and len(set(route["paths"])) == len(route["paths"]))

    def _request(self, method, path, credential, body=None):
        if "app_identity" in self.policy:
            _require(method == "POST" and self.token)
            return _token_request(method, path, self.token, body, success=201)
        return _transport(method, path, credential, body, expected=self.policy["credential_sha256"])

    def _scope(self, job):
        route, packet = self.policy["routes"][job["outcome"]], job["packet"]
        repair = packet["repair"]
        binding = repair["packet"]["binding"]
        p = self.engine
        _require(set(job) == _JOB and re.fullmatch(r"[0-9a-f]{64}", job["id"])
                 and job["action"] == "publish" and job["worker"] == "publication"
                 and job["project"] == p["project"] and job["criterion"] == route["criterion"]
                 and packet["repository"] == p["repository"] and packet["generation"] == p["generation"]
                 and packet["input_revision"] == route["base"]
                 and _sha(job["revision"]) == repair["candidate"] != route["base"]
                 and re.fullmatch(r"[0-9a-f]{64}", repair["id"])
                 and repair["action"] == repair["packet"]["operation"] == repair["packet"]["phase"] == "repair"
                 and repair["status"] == "pass" and repair["project"] == job["project"]
                 and repair["outcome"] == job["outcome"] and repair["criterion"] == job["criterion"]
                 and repair["revision"] == repair["packet"]["input_revision"] == route["base"]
                 and all(repair["packet"][k] == p[k] for k in ("repository", "generation"))
                 and binding["project"] == job["project"] and binding["repository"] == p["repository"]
                 and binding["verified"] is True and "repair" in binding["capabilities"]
                 and binding["worker"] == repair["worker"] == route["worker"]
                 and binding["principal"] == route["principal"]
                 and all(isinstance(repair[k], str) and repair[k].strip() for k in
                         ("session", "lease", "native_id", "evidence"))
                 and all(binding[k] == repair[k] for k in ("session", "lease")))
        return route, repair, route["prefix"] + job["revision"]

    def _object(self, root, kind, ident, limit):
        _require(int(_git(root, "cat-file", "-s", ident)) <= limit)
        with subprocess.Popen(
            ["/usr/bin/git", "--no-optional-locks", "cat-file", kind, ident], cwd=root,
            env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                 "GIT_NO_REPLACE_OBJECTS": "1"},
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as child:
            try:
                raw, _ = child.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()
                raise
        _require(child.returncode == 0 and len(raw) <= limit and _hash(kind, raw) == ident)
        return raw

    def _package(self, job):
        route, repair, _ = self._scope(job)
        head, base = job["revision"], route["base"]
        checkouts = _directory(self.policy["checkouts"])
        key = sha256(("candidate:" + repair["id"]).encode()).hexdigest()
        record = _decode(_read_private(checkouts / (".repair-" + head), 8192))
        _require(record == dict(scope={k: job[k] for k in ("project", "outcome", "criterion")},
                                generation=self.engine["generation"], evidence=repair["evidence"],
                                provision=key))
        root = _directory(checkouts / key)
        _checkout(root, self.engine["repository"], head, None)
        raw = self._object(root, "commit", head, 4096)
        message = "Package authorized local repair " + key
        email = "repair-" + key[:16] + "@workers.invalid"
        ident = f"Local repair worker <{email}> ".encode()
        match = re.fullmatch(rb"tree ([0-9a-f]{40})\nparent " + base.encode()
                             + rb"\nauthor " + re.escape(ident) + rb"([0-9]{1,11}) \+0000"
                             + rb"\ncommitter " + re.escape(ident) + rb"\2 \+0000\n\n"
                             + message.encode() + rb"\n", raw)
        _require(match is not None)
        # Git Data hashes the message verbatim. Preserve the final newline
        # from the validated local object in both the scan and the request.
        message = raw.split(b"\n\n", 1)[1].decode("ascii")
        timestamp = datetime.fromtimestamp(int(match[2]), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        author = dict(name="Local repair worker", email=email, date=timestamp)
        base_tree = _sha(_git(root, "rev-parse", base + "^{tree}"))
        changes = _git(root, "diff-tree", "--no-commit-id", "--full-index", "--raw",
                       "--no-renames", "--no-abbrev", "-r", base, head).splitlines()
        _require(0 < len(changes) <= len(route["paths"]))
        entries, blobs, remaining = [], {}, route["max_bytes"]
        for change in changes:
            row = re.fullmatch(r":(100644|100755) \1 ([0-9a-f]{40}) ([0-9a-f]{40}) M\t(.+)", change)
            _require(row is not None and row[4] in route["paths"] and row[2] != row[3])
            content = self._object(root, "blob", row[3], remaining)
            _require(content and b"\0" not in content)
            content.decode("utf-8")
            remaining -= len(content)
            blobs[row[3]] = dict(content=base64.b64encode(content).decode(), encoding="base64")
            entries.append(dict(path=row[4], mode=row[1], type="blob", sha=row[3]))
        tree = match[1].decode()
        return dict(base_tree=base_tree, blobs=blobs, tree=entries,
                    commit=dict(message=message, tree=tree, parents=[base], author=author, committer=author))

    def _repo(self):
        git = self.github
        p = git.policy
        repo = git.get(git.root)
        _require(repo["id"] == p["repository_id"] and repo["full_name"] == p["repository"]
                 and repo["default_branch"] != "stage" and repo["archived"] is False
                 and repo["disabled"] is False)
        return repo

    def _writer(self):
        git = self.github
        credential = self.policy["credential"]
        _require(not Path(credential).samefile(git.policy["credential"])
                 and sha256(_read_private(credential, 8192)).hexdigest() == self.policy["credential_sha256"])
        if "app_identity" in self.policy:
            app = dict(key=credential, identity=self.policy["app_identity"])
            if not self.token:
                self.token = app_token(app, git, self.policy["author"], publisher=True)
            return
        user = self.request("GET", "/user", credential)
        repo = self.request("GET", git.root, credential)
        visible = self.request("GET", "/user/repos?affiliation=owner,collaborator,organization_member&per_page=100",
                               credential)
        _require(isinstance(visible, list) and len(visible) == 1
                 and _id(visible[0]["id"]) == git.policy["repository_id"]
                 and visible[0]["full_name"] == git.policy["repository"])
        _require(_id(user["id"]) == self.policy["author"] and user["type"] == "User"
                 and repo["id"] == git.policy["repository_id"]
                 and repo["full_name"] == git.policy["repository"]
                 and repo["permissions"]["push"] is True and repo["permissions"]["admin"] is False)

    def _find_ref(self, branch):
        try:
            return self.github.get(self.github.root + "/git/ref/heads/" + branch)
        except _NotFound:
            return None

    def _pulls(self, branch):
        owner = self.engine["repository"].split("/")[0]
        rows = self.github.get(self.github.root + "/pulls?" + urlencode(
            {"state": "all", "head": owner + ":" + branch, "per_page": 100},
        ))
        _require(isinstance(rows, list) and len(rows) < 100)
        return rows

    def _remote(self, job, package, *, branch_present=False):
        route, _, branch = self._scope(job)
        git = self.github
        self._repo()
        _require(git._stage(route["base"])[0] >= 1)
        base = git.get(git.root + "/git/commits/" + route["base"])
        _require(base["sha"] == route["base"] and base["tree"]["sha"] == package["base_tree"])
        current = self._find_ref(branch)
        if branch_present:
            _require(current and current["ref"] == "refs/heads/" + branch
                     and current["object"]["type"] == "commit" and current["object"]["sha"] == job["revision"])
        else:
            _require(current is None)
        _require(self._pulls(branch) == [])

    def _scan(self, job, package):
        pin = self.policy["scanner"]
        path = Path(pin["path"])
        _require(not path.is_relative_to(Path(self.policy["checkouts"]))
                 and path != Path(self.policy["credential"]))
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        _require(path.is_absolute() and path.resolve(strict=True) == path)
        payload = dict(project=job["project"], outcome=job["outcome"], revision=job["revision"],
                       reservation=job["id"], package=package)
        with os.fdopen(os.open(path, flags), "rb") as executable:
            info = os.fstat(executable.fileno())
            _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                     and not info.st_mode & 0o022 and 0 < info.st_size <= 1_000_000
                     and info.st_mode & stat.S_IXUSR
                     and sha256(executable.read(1_000_001)).hexdigest() == pin["sha256"])
            fd = executable.fileno()
            result = subprocess.run([f"/proc/self/fd/{fd}"], pass_fds=(fd,), cwd=path.parent, env={},
                                    input=json.dumps(payload).encode(), stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=10, check=True)
        approved = _decode(result.stdout)
        _require(isinstance(approved, dict) and set(approved) == {"approved", "digest"}
                 and approved["approved"] is True and approved["digest"] == digest(payload))

    def ready(self, job):
        """Check the local package and remote preconditions with reads only."""
        try:
            self._remote(job, self._package(job))
            self._writer()
            return True
        except _ERRORS:
            return False

    def submit(self, job, current):
        route, _, branch = self._scope(job)
        package = self._package(job)
        self._remote(job, package)
        root = self.github.root

        def create(path, body, *, present=False):
            _require(self._package(job) == package)
            self._remote(job, package, branch_present=present)
            if path in ("/git/refs", "/pulls"):
                commit = self.github.get(root + "/git/commits/" + job["revision"])
                _require(commit["sha"] == job["revision"] and commit["tree"]["sha"] == package["commit"]["tree"]
                         and [row["sha"] for row in commit["parents"]] == [route["base"]])
            self._writer()
            self._scan(job, package)
            _require(current() is True and self.permitted(job) is True)
            return self.request("POST", root + path, self.policy["credential"], body)

        for ident, blob in package["blobs"].items():
            _require(create("/git/blobs", blob)["sha"] == ident)
        _require(create("/git/trees", dict(base_tree=package["base_tree"], tree=package["tree"]))["sha"]
                 == package["commit"]["tree"])
        _require(create("/git/commits", package["commit"])["sha"] == job["revision"])
        create("/git/refs", dict(ref="refs/heads/" + branch, sha=job["revision"]))
        create("/pulls", dict(title="Authorized local repair", body=self._body(job),
                              head=branch, base="stage", draft=False), present=True)
        return self.readback(job)

    @staticmethod
    def _body(job):
        return "Publication reservation " + job["id"]

    def readback(self, job):
        route, _, branch = self._scope(job)
        git = self.github
        p = git.policy
        self._repo()
        _require(git._stage(route["base"])[0] >= 1)
        rows = self._pulls(branch)
        if not rows:
            return None
        [row] = rows
        number = _id(row["number"])
        pr = git.get(git.root + f"/pulls/{number}")
        native = self._find_ref(branch)
        url = f'https://github.com/{p["repository"]}/pull/{number}'
        _require(native and native["ref"] == "refs/heads/" + branch
                 and native["object"]["type"] == "commit" and native["object"]["sha"] == job["revision"]
                 and _id(pr["number"]) == number and pr["html_url"] == url
                 and pr["state"] == "open" and pr["draft"] is False and pr["merged"] is False
                 and pr["title"] == "Authorized local repair" and pr["body"] == self._body(job)
                 and _id(pr["user"]["id"]) == self.policy["author"])
        for side, ref, revision in (("head", branch, job["revision"]), ("base", "stage", route["base"])):
            value = pr[side]
            _require(value["ref"] == ref and value["sha"] == revision
                     and _id(value["repo"]["id"]) == p["repository_id"]
                     and value["repo"]["full_name"] == p["repository"])
        commit = git.get(git.root + "/git/commits/" + job["revision"])
        _require(commit["sha"] == job["revision"] and [row["sha"] for row in commit["parents"]] == [route["base"]])
        return dict(job, status="pass", native_id=str(number), evidence=url)
