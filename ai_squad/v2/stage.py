"""Optional one-shot integration. No release targets or branch pushes."""
from copy import deepcopy
from datetime import datetime, timezone
from http.client import HTTPException
import re

from .integration import _NotFound, _id, _request, _require, _sha, _token_request
from .reviewer import app_token


_THREADS = """query($owner:String!, $name:String!, $number:Int!) {
 repository(owner:$owner, name:$name) {
  databaseId pullRequest(number:$number) {
   baseRefOid headRefOid reviewDecision reviewThreads(first:100) {
    pageInfo { hasNextPage } nodes { isResolved }
   }
  }
 }
}"""


class ProtectedStage:
    """Only the live supervisor constructs this adapter inside the writer fence."""

    def __init__(self, github, engine, policy, permitted, *, request=_request):
        self.github, self.engine = github, deepcopy(engine)
        self.policy, self.permitted, self.request = deepcopy(policy), permitted, request
        p = github.policy
        _require(p["branch"] == "stage" and not p.get("comment_reviewers")
                 and set(policy) in ({"author", "credential", "routes"},
                                     {"author", "credential", "routes", "app_identity"})
                 and _id(policy["author"]) not in p["reviewers"].values()
                 and isinstance(policy["routes"], dict) and policy["routes"])
        for key, route in policy["routes"].items():
            _require(key and key not in engine.get("diagnostics", [])
                     and set(route) == {"criterion", "base", "prefix"}
                     and route["criterion"] and _sha(route["base"])
                     and re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-]+-", route["prefix"]))

    def _scope(self, job):
        packet = job["packet"]
        review = packet["review"]
        route = self.policy["routes"][job["outcome"]]
        _require(job["action"] == "stage" and job["worker"] == "integration"
                 and job["project"] == self.engine["project"]
                 and packet["generation"] == self.engine["generation"]
                 and packet["repository"] == self.engine["repository"]
                 and packet["input_revision"] == route["base"]
                 and job["criterion"] == route["criterion"])
        item = dict(id=job["outcome"], criterion=job["criterion"], revision=route["base"])
        context = self.github._context(self.engine, item, job["revision"], review)
        return item, review, route, context

    def _open(self, job):
        _, review, route, context = self._scope(job)
        principal, head, base, _, number, ident, pull = context
        git = self.github
        p = git.policy
        repo = git.get(git.root)
        _require(_id(repo["id"]) == p["repository_id"] and repo["full_name"] == p["repository"]
                 and repo["default_branch"] != "stage" and repo["allow_merge_commit"] is True)
        pr = git.get(pull)
        _require(_id(pr["number"]) == number and pr["state"] == "open" and pr["merged"] is False
                 and pr["draft"] is False and pr["mergeable"] is True and pr["mergeable_state"] == "clean"
                 and pr["base"]["ref"] == "stage" and pr["base"]["sha"] == base
                 and pr["head"]["sha"] == head and head != base
                 and pr["head"]["ref"] == route["prefix"] + head
                 and _id(pr["user"]["id"]) == self.policy["author"])
        for side in ("base", "head"):
            origin = pr[side]["repo"]
            _require(_id(origin["id"]) == p["repository_id"] and origin["full_name"] == p["repository"])
        source = git.get(f"{git.root}/git/commits/{head}")
        _require(source["sha"] == head and [v["sha"] for v in source["parents"]] == [base])
        minimum, protection = git._stage(base)
        _require(minimum >= 1)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        approval = git._reviews(pull, review, ident, principal, self.policy["author"], minimum, now)
        _require(approval["state"] == "APPROVED")
        git._checks(head, now, pre_merge=True)
        owner, name = p["repository"].split("/")
        response = self.request("POST", "/graphql", p["credential"],
                                dict(query=_THREADS, variables=dict(owner=owner, name=name, number=number)))
        _require(not response.get("errors"))
        project = response["data"]["repository"]
        current = project["pullRequest"]
        threads = current["reviewThreads"]
        _require(_id(project["databaseId"]) == p["repository_id"]
                 and current["baseRefOid"] == base and current["headRefOid"] == head
                 and current["reviewDecision"] == "APPROVED"
                 and threads["pageInfo"]["hasNextPage"] is False
                 and isinstance(threads["nodes"], list)
                 and all(row["isResolved"] is True for row in threads["nodes"])
                 and git._stage(base) == (minimum, protection))
        return pull

    def _strict_base(self, base):
        git = self.github
        try:
            classic = git.get(git.branch + "/protection")
        except _NotFound:
            rows = git.get(git.root + "/rules/branches/stage")
            ids = {_id(r["ruleset_id"]) for r in rows}
            _require(ids)
            for ident in ids:
                rule = git.get(f"{git.root}/rulesets/{ident}")
                _require(rule["enforcement"] == "active" and rule["bypass_actors"] == [])
        else:
            _require(classic["enforce_admins"]["enabled"] is True
                     and classic["required_status_checks"]["strict"] is True
                     and classic["allow_force_pushes"]["enabled"] is False
                     and classic["required_pull_request_reviews"]["dismiss_stale_reviews"] is True)
        _require(git._stage(base)[0] >= 1)
        _require(git.get(git.branch)["commit"]["sha"] == base)

    def ready(self, job):
        try:
            self._open(job)
            self._strict_base(job["packet"]["input_revision"])
            return True
        except (ValueError, OSError, AttributeError, TypeError, LookupError, HTTPException):
            return False

    def submit(self, job, current):
        pull = self._open(job)
        git, base = self.github, job["packet"]["input_revision"]
        request, credential = self.request, self.policy["credential"]
        if "app_identity" in self.policy:
            app = dict(key=credential, identity=self.policy["app_identity"])
            credential = app_token(app, git, self.policy["author"], publisher=True)
            request = _token_request
        _require(current() is True and self.permitted(job) is True)
        # GitHub leases the head. Strict required checks enforce ancestry
        # server-side. With a single direct child and no bypass or rewinds,
        # no newer stage can be a proper ancestor of the leased head.
        self._strict_base(base)
        request("PUT", pull + "/merge", credential, dict(sha=job["revision"], merge_method="merge"))
        # A successful HTTP response is never sufficient for test dispatch.
        return self.readback(job)

    def readback(self, job):
        item, review, route, context = self._scope(job)
        _, head, _, _, _, _, pull = context
        git = self.github
        pr = git.get(pull)
        if pr["merged"] is not True:
            return None
        _require(pr["head"]["ref"] == route["prefix"] + head
                 and _id(pr["user"]["id"]) == self.policy["author"])
        proof = git.integration(self.engine, item, head, review)
        if proof is None:
            return None
        _require(proof["manifest"]["review"]["state"] == "APPROVED" and git._stage(proof["frozen"])[0] >= 1)
        return dict(job, status="pass", native_id=proof["frozen"], evidence=proof["evidence"],
                    baseline=proof["baseline"], verified=True, protected=True, digest=proof["digest"])
