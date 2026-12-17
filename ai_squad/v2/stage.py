"""Optional one-shot integration. No release targets or branch pushes."""
from copy import deepcopy
from datetime import datetime, timezone
from http.client import HTTPException
import re
import os
import json
import stat
import subprocess
from pathlib import Path
from hashlib import sha256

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


def policy_read(pin, repo, ident):
    """Separate trusted reader. No URL, options or credentials from a worker."""
    path = Path(pin["executable"])
    _require(set(pin) == {"executable", "sha256"} and path.is_absolute()
             and path.resolve(strict=True) == path and _id(ident)
             and re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-][A-Za-z0-9_.-]*", repo))
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        st = os.fstat(f.fileno())
        _require(stat.S_ISREG(st.st_mode) and st.st_uid in (0, os.getuid())
                 and st.st_mode & 0o100 and not st.st_mode & 0o022
                 and 0 < st.st_size <= 1000000 and sha256(f.read()).hexdigest() == pin["sha256"])
        f.seek(0)
        result = subprocess.run([f"/proc/self/fd/{f.fileno()}", repo, str(ident)],
                                cwd="/", env={}, pass_fds=(f.fileno(),), timeout=10,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    _require(result.returncode == 0 and len(result.stdout) <= 500000)
    row = json.loads(result.stdout)
    _require(row["id"] == ident and row["source"] == repo and row["source_type"] == "Repository"
             and isinstance(row["bypass_actors"], list))
    return row


class ProtectedStage:
    """Only the live supervisor constructs this adapter inside the writer fence."""

    def __init__(self, github, engine, policy, permitted, *, request=_request, credential=app_token, put=_token_request,
                 adoptions=None):
        self.adoptions = adoptions or {}
        self.github, self.engine = github, deepcopy(engine)
        self.policy, self.permitted, self.request = deepcopy(policy), permitted, request
        self.credential, self.put = credential, put
        p = github.policy
        _require(p["branch"] == "stage" and not p.get("comment_reviewers")
                 and set(policy) == {"author", "credential", "routes", "app_identity",
                                     "destination_ruleset", "ruleset_reader"}
                 and _id(policy["destination_ruleset"])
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

    def _source(self, job, number, *, merged=False):
        from .existing import target
        adopted = target(self.github, self.adoptions, job, job["packet"]["review"], merged=merged)
        if adopted:
            pin, _ = adopted
            _require(pin["number"] == number)
            return pin["ref"], pin["author"]
        return self.policy["routes"][job["outcome"]]["prefix"] + job["revision"], self.policy["author"]

    def _supplement_checks(self, plan):
        from .adoption import verify
        route = self.policy["routes"][plan["outcome"]]
        head, base = plan["head"], plan["base"]
        _require(route["base"] == base and route["criterion"] == plan["criterion"])
        pin = dict(base=base, head=head, ref=route["prefix"] + head, number=plan["number"],
                   author=self.policy["author"], principal=plan["principal"], criterion=plan["criterion"])
        _require(verify(self.github, pin) == plan["url"])
        checks = self.github._checks(head, datetime.now(timezone.utc).replace(tzinfo=None), pre_merge=True)
        _require(verify(self.github, pin) == plan["url"])
        return checks

    def supplement(self, published, rejected):
        """Bind the failed review and publication to current required checks."""
        from .delivery import _key
        _require(published["status"] == "pass" and published["action"] == "publish"
                 and rejected["status"] == "fail" and rejected["action"] == "review"
                 and all(published[k] == rejected[k] for k in ("outcome", "project", "revision", "criterion"))
                 and all(published["packet"][k] == rejected["packet"][k]
                         for k in ("generation", "repository", "input_revision")))
        plan = dict(outcome=rejected["outcome"], criterion=rejected["criterion"], head=rejected["revision"],
                    base=rejected["packet"]["input_revision"], url=published["evidence"],
                    number=int(published["native_id"]), publication=published["id"],
                    principal=rejected["packet"]["binding"]["principal"], rejection=rejected["id"],
                    prior=_key(rejected))
        plan["checks"] = self._supplement_checks(plan)
        return plan

    def supplement_current(self, plan):
        return self._supplement_checks(plan) == plan["checks"]

    def failed_checks(self, job):
        """Only definitive failures on the publisher's own, still-open PR qualify."""
        from .adoption import verify
        from .integration import _time
        _, review, route, context = self._scope(job)
        principal, head, base, _, number, ident, pull = context
        git = self.github
        author = self.policy["author"]
        pin = dict(base=base, head=head, ref=route["prefix"] + head, number=number,
                   author=author, principal=principal, criterion=job["criterion"])
        url = verify(git, pin)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        minimum, protection = git._stage(base)
        _require(minimum >= 1 and review.get("attested") is True and
                 git._reviews(pull, review, ident, principal, author, minimum, now)["state"] == "APPROVED")
        result = git.get(f"{git.root}/commits/{head}/check-runs?filter=latest&per_page=100")
        rows = result["check_runs"]
        _require(isinstance(rows, list) and type(result["total_count"]) is int
                 and result["total_count"] == len(rows) <= 100)
        required = git.policy["checks"]
        checks = {}
        for row in rows:
            name = row["name"]
            if name not in required:
                continue
            _require(name not in checks and row["head_sha"] == head
                     and _id(row["app"]["id"]) == required[name])
            if row["status"] != "completed" or row["conclusion"] not in ("success", "failure"):
                return None
            _require(_time(row["completed_at"]) <= now)
            checks[name] = dict(id=_id(row["id"]), app=required[name], result=row["conclusion"])
        _require(len({x["id"] for x in checks.values()}) == len(checks))
        if checks.keys() != required.keys() or not any(x["result"] == "failure" for x in checks.values()):
            return None
        _require(verify(git, pin) == url)
        self._approval(number, head, base, minimum, protection)
        return dict(head=head, base=base, url=url, checks=checks)

    def _open(self, job):
        _, review, route, context = self._scope(job)
        principal, head, base, _, number, ident, pull = context
        git = self.github
        p = git.policy
        ref, author = self._source(job, number)
        repo = git.get(git.root)
        _require(_id(repo["id"]) == p["repository_id"] and repo["full_name"] == p["repository"]
                 and repo["default_branch"] != "stage" and repo["allow_merge_commit"] is True)
        pr = git.get(pull)
        _require(_id(pr["number"]) == number and pr["state"] == "open" and pr["merged"] is False
                 and pr["draft"] is False and pr["mergeable"] is True and pr["mergeable_state"] == "clean"
                 and pr["base"]["ref"] == "stage" and pr["base"]["sha"] == base
                 and pr["head"]["sha"] == head and head != base
                 and pr["head"]["ref"] == ref
                 and _id(pr["user"]["id"]) == author)
        for side in ("base", "head"):
            origin = pr[side]["repo"]
            _require(_id(origin["id"]) == p["repository_id"] and origin["full_name"] == p["repository"])
        source = git.get(f"{git.root}/git/commits/{head}")
        _require(source["sha"] == head and [v["sha"] for v in source["parents"]] == [base])
        minimum, protection = git._stage(base)
        _require(minimum >= 1)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        approval = git._reviews(pull, review, ident, principal, author, minimum, now)
        _require(approval["state"] == "APPROVED")
        git._checks(head, now, pre_merge=True)
        self._approval(number, head, base, minimum, protection)
        return pull

    def _approval(self, number, head, base, minimum, protection):
        git = self.github
        p = git.policy
        owner, name = p["repository"].split("/")
        query = dict(query=_THREADS, variables=dict(owner=owner, name=name, number=number))
        response = (git.reader.request("POST", "/graphql", query) if git.reader is not None
                    else self.request("POST", "/graphql", p["credential"], query))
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

    def _strict_base(self, base):
        git = self.github
        try:
            classic = git.get(git.branch + "/protection")
        except _NotFound:
            rows = git.get(git.root + "/rules/branches/stage")
            ids = {_id(r["ruleset_id"]) for r in rows}
            _require(ids)
            for ident in ids:
                rule = policy_read(self.policy["ruleset_reader"], git.policy["repository"], ident)
                _require(rule["enforcement"] == "active" and rule["bypass_actors"] == [])
        else:
            _require(classic["enforce_admins"]["enabled"] is True
                     and classic["required_status_checks"]["strict"] is True
                     and classic["allow_force_pushes"]["enabled"] is False
                     and classic["required_pull_request_reviews"]["dismiss_stale_reviews"] is True)
        _require(git._stage(base)[0] >= 1)
        _require(git.get(git.branch)["commit"]["sha"] == base)

    def _destination(self, job, pull):
        """The merge API leases only the head. Fence all other destinations on the server."""
        git = self.github
        ident = self.policy["destination_ruleset"]
        rules = policy_read(self.policy["ruleset_reader"], git.policy["repository"], ident)
        _require(_id(rules["id"]) == ident and rules["target"] == "branch"
                 and rules["source_type"] == "Repository" and rules["source"] == git.policy["repository"]
                 and rules["enforcement"] == "active"
                 and rules["conditions"] == {"ref_name": {"include": ["~ALL"], "exclude": ["refs/heads/stage"]}}
                 and any(rule["type"] == "update" and not rule.get("parameters")
                         for rule in rules["rules"])
                 and isinstance(rules["bypass_actors"], list)
                 and all(row["actor_type"] == "RepositoryRole" and row["actor_id"] == 5
                         and row["bypass_mode"] == "always" for row in rules["bypass_actors"]))
        # An installation with only contents/PR write is not an administrator.
        # Recheck even if the server would reject the new destination.
        pr = git.get(pull)
        _require(pr["state"] == "open" and pr["draft"] is False and pr["base"]["ref"] == "stage"
                 and pr["base"]["sha"] == job["packet"]["input_revision"]
                 and pr["head"]["sha"] == job["revision"]
                 and pr["base"]["repo"]["id"] == git.policy["repository_id"])

    def ready(self, job):
        try:
            pull = self._open(job)
            self._destination(job, pull)
            self._strict_base(job["packet"]["input_revision"])
            return True
        except (ValueError, OSError, AttributeError, TypeError, LookupError, HTTPException, subprocess.SubprocessError):
            return False

    def submit(self, job, current):
        pull = self._open(job)
        base = job["packet"]["input_revision"]
        app = dict(key=self.policy["credential"], identity=self.policy["app_identity"])
        credential = self.credential(app, self.github, self.policy["author"], publisher=True)
        _require(current() is True and self.permitted(job) is True)
        # GitHub leases the head. Strict required checks enforce ancestry
        # server-side. With a single direct child and no bypass or rewinds,
        # no newer stage can be a proper ancestor of the leased head.
        self._strict_base(base)
        if job["outcome"] in self.adoptions:
            self._source(job, int(pull.rsplit("/", 1)[1]))
        self._destination(job, pull)
        self.put("PUT", pull + "/merge", credential, dict(sha=job["revision"], merge_method="merge"))
        # A successful HTTP response is never sufficient for test dispatch.
        return self.readback(job)

    def readback(self, job):
        item, review, route, context = self._scope(job)
        _, head, _, _, number, _, pull = context
        git = self.github
        pr = git.get(pull)
        if pr["merged"] is not True:
            return None
        ref, author = self._source(job, number, merged=True)
        _require(pr["head"]["ref"] == ref
                 and _id(pr["user"]["id"]) == author)
        proof = git.integration(self.engine, item, head, review)
        if proof is None:
            return None
        _require(proof["manifest"]["review"]["state"] == "APPROVED" and git._stage(proof["frozen"])[0] >= 1)
        return dict(job, status="pass", native_id=proof["frozen"], evidence=proof["evidence"],
                    baseline=proof["baseline"], verified=True, protected=True, digest=proof["digest"])
