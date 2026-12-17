"""Credential boundary for independent review. The native worker receives no GitHub token."""
import base64
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time

from .integration import _id, _require, _sha, _token_request


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def _sign(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as file:
        st = os.fstat(file.fileno())
        _require(Path(path).resolve(strict=True) == Path(path) and stat.S_ISREG(st.st_mode)
                 and st.st_uid == os.getuid() and st.st_nlink == 1 and not st.st_mode & 0o077
                 and st.st_size < 20000)
        key = json.load(file)
    now = int(time.time())
    claim = dict(iat=now-60, exp=now+240, iss=_id(key["app"]))
    msg = (_b64(b'{"alg":"RS256","typ":"JWT"}') + b"." +
           _b64(json.dumps(claim, separators=(",", ":")).encode()))
    with os.fdopen(os.memfd_create("signing"), "wb") as handle:
        handle.write(key["pem"].encode("ascii"))
        handle.seek(0)
        signature = subprocess.run(
            ["/usr/bin/openssl", "dgst", "-sha256", "-sign", f"/proc/self/fd/{handle.fileno()}",
             "-passin", "pass:"], input=msg, env={}, timeout=5, check=True,
            pass_fds=(handle.fileno(),), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ).stdout
    return key["app"], (msg + b"." + _b64(signature)).decode("ascii")


def identify(path, request=_token_request, *, publisher=False):
    """Verify the App and installation before minting any installation token."""
    ident, jwt = _sign(path)
    app = request("GET", "/app", jwt)
    _require(_id(app["id"]) == ident and app.get("public", False) is False
             and re.fullmatch("[a-z0-9-]+", app["slug"]) and app["events"] == [])
    installations = request("GET", "/app/installations?per_page=100", jwt)
    _require(len(installations) == 1)
    installation = installations[0]
    permissions = {"pull_requests": "write", "metadata": "read"}
    if publisher:
        permissions["contents"] = "write"
    _require(installation["repository_selection"] == "selected" and installation["suspended_at"] is None
             and _id(installation["app_id"]) == ident and installation["app_slug"] == app["slug"]
             and app["permissions"] == permissions == installation["permissions"]
             and installation["events"] == [] and _id(app["owner"]["id"]) == installation["account"]["id"])
    return dict(app=ident, installation=_id(installation["id"]), owner=app["owner"]["id"],
                slug=app["slug"]), jwt


def app_token(policy, github, actor, *, publisher=False, request=_token_request):
    # The GitHub repository permission is distinct from permission to
    # create a review. Never infer consent from the installation itself.
    counted = policy.get("require_repository_write", False)
    _require(type(counted) is bool and not (publisher and counted))
    write = publisher or counted
    app, jwt = identify(policy["key"], request, publisher=write)
    _require(app == policy["identity"])
    login = app["slug"] + "[bot]"
    bot = github.get("/users/" + app["slug"] + "%5Bbot%5D")
    _require(bot["login"] == login and bot["type"] == "Bot" and _id(bot["id"]) == actor)
    permissions = {"pull_requests": "write"}
    if write:
        permissions["contents"] = "write"
    grant = request("POST", f'/app/installations/{app["installation"]}/access_tokens', jwt,
                    {"repository_ids": [github.policy["repository_id"]], "permissions": permissions}, success=201)
    _require(grant["permissions"] == {"metadata": "read", **permissions})
    repos = request("GET", "/installation/repositories?per_page=100", grant["token"])
    _require(repos["total_count"] == len(repos["repositories"]) == 1)
    repo = repos["repositories"][0]
    _require(repo["id"] == github.policy["repository_id"] and repo["full_name"] == github.policy["repository"]
             and repo["owner"]["id"] == app["owner"])
    return grant["token"]


class ReviewSubmission:
    """Bind a previously verified, independent worker PASS to one exact PR head."""

    def __init__(self, github, engine, policy, permitted, *, credential=app_token, request=_token_request,
                 adoptions=None):
        self.adoptions = adoptions or {}
        self.github, self.engine, self.policy = github, engine, policy
        self.permitted, self.credential, self.request = permitted, credential, request
        _require(set(policy) - {"require_repository_write"} == {"key", "identity", "principal", "author"}
                 and type(policy.get("require_repository_write", False)) is bool
                 and _id(policy["author"]) != github.policy["reviewers"][policy["principal"]]
                 and github.policy["branch"] == "stage" and not github.policy.get("comment_reviewers")
                 and all(github.policy[k] == engine[k] for k in ("project", "repository", "generation")))

    def _target(self, job):
        p, packet = self.github.policy, job["packet"]
        review, published = packet["review"], packet["published"]
        head, base = _sha(job["revision"]), _sha(packet["input_revision"])
        binding = review["packet"]["binding"]
        principal = self.policy["principal"]
        from .existing import target
        adopted = target(self.github, self.adoptions, job, review)
        if adopted:
            route, url = adopted
            _require(published is None and principal == route["principal"])
            number, author = route["number"], route["author"]
            records = (review,)
        else:
            _require(isinstance(published, dict))
            number, author = int(published["native_id"]), self.policy["author"]
            url = f'https://github.com/{p["repository"]}/pull/{_id(number)}'
            _require(published["action"] == "publish" and published["status"] == "pass"
                     and published["evidence"] == url)
            records = (review, published)
        _require(head != base and job["action"] == "attest" and job["worker"] == "review-submission"
                 and job["project"] == p["project"] and review["status"] == "pass"
                 and review["action"] == review["packet"]["phase"] == "review"
                 and all(r[k] == job[k] for r in records
                         for k in ("project", "outcome", "criterion", "revision"))
                 and all(r["packet"][k] == packet[k] for r in records
                         for k in ("repository", "generation", "input_revision"))
                 and all(packet[k] == p[k] for k in ("repository", "generation"))
                 and binding["project"] == p["project"] and binding["repository"] == p["repository"]
                 and binding["verified"] is True and binding["principal"] == principal
                 and "review" in binding["capabilities"] and review["packet"]["exclude"]
                 and principal not in review["packet"]["exclude"]
                 and all(review[k] and review[k] == binding[k] for k in ("worker", "lease", "session"))
                 and review["native_id"] and re.fullmatch("[a-f0-9]{64}", review["id"])
                 and url in review["packet"]["references"]
                 and review["evidence"] == "review-pass/" + review["id"] + "/" + head)
        pull = self.github.root + "/pulls/" + str(number)
        pr = self.github.get(pull)
        _require(pr["number"] == number and pr["state"] == "open" and pr["draft"] is False
                 and pr["merged"] is False and pr["user"]["id"] == author
                 and pr["base"]["sha"] == base and pr["base"]["ref"] == "stage"
                 and pr["head"]["sha"] == head and all(
                     pr[k]["repo"]["id"] == p["repository_id"] and pr[k]["repo"]["full_name"] == p["repository"]
                     for k in ("base", "head")))
        return (pull + "/reviews", url, p["reviewers"][principal],
                f'Technical PASS {head}\nReservation {review["id"]}')

    def _lookup(self, target, job):
        path, url, actor, body = target
        rows = self.github.get(path + "?per_page=100")
        _require(isinstance(rows, list) and len(rows) < 100)
        matches = [row for row in rows if row["user"]["id"] == actor and row["commit_id"] == job["revision"]]
        if not matches:
            return None
        _require(len(matches) == 1)
        row = matches[0]
        ident = _id(row["id"])
        _require(row["state"] == "APPROVED" and row["body"] == body
                 and row["html_url"] == url + "#pullrequestreview-" + str(ident))
        return dict(job, status="pass", native_id=str(ident), evidence=row["html_url"])

    def ready(self, job):
        return self._lookup(self._target(job), job) is None

    def submit(self, job, current):
        path, _, actor, body = self._target(job)
        token = self.credential(self.policy, self.github, actor)
        _require(current() is True and self.permitted(job) is True and self.ready(job))
        self.request("POST", path, token, dict(event="APPROVE", body=body, commit_id=job["revision"]), success=200)
        return self.readback(job)

    def readback(self, job):
        return self._lookup(self._target(job), job)
