"""Read-only evidence for a protected, same-repository GitHub PR merge.

GitHubIntegration(policy) takes a private, generation-bound policy, for example
{"project":"demo","repository":"org/repo","repository_id":123,"generation":"grant",
 "branch":"stage","reviewers":{"independent-reviewer":789},"checks":{"build":456},
 "credential":"/absolute/path/to/private-reader.json"}. IDs are numeric GitHub
repository, user and check producer App IDs respectively. The owner-only JSON
file contains a token under "token" with read access to metadata, contents,
protection, PRs and checks. Inject get(path) returning decoded JSON for fixtures.

The engine authenticates and separates worker principals. Its reviewer must
return the submitted review URL as evidence. Only explicit "comment_reviewers"
(a list of principals) may use a shared account with no formal approval rule.
Such a COMMENTED review must begin with two lines, "Technical PASS <head SHA>"
and "Reservation <review job ID>". This cannot satisfy formal approval.

Require strict classic protection or effective branch rules and the configured
check runs on both the reviewed head and the merge. The input revision is the exact pre-merge base.
The result's revision identifies the review, frozen identifies the commit for
testing and acceptance. Revalidate the proof before reuse. No write or release
authority. Unsupported policies, truncated results and uncertainty hold work.
"""
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from http.client import HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
import selectors
import signal
import stat
import subprocess
from time import monotonic
from urllib.parse import parse_qs, urlencode

from .workers import _decode

from .learning import fingerprint


def _require(ok):
    if not ok:
        raise ValueError("unverified integration")


def _id(value):
    _require(type(value) is int and value > 0)
    return value


def _sha(value):
    _require(re.fullmatch("[0-9a-f]{40}", value))
    return value


def _time(value):
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")


class _NotFound(ConnectionError):
    """Only HTTP 404 permits discovery of the alternative protection mechanism."""


def _read(path, credential):
    return _request("GET", path, credential)


def _request(method, path, credential, body=None):
    _require(os.path.isabs(credential))
    with os.fdopen(os.open(credential, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        mode = os.fstat(file.fileno())
        _require(stat.S_ISREG(mode.st_mode) and mode.st_uid == os.getuid()
                 and not mode.st_mode & 0o077)
        token = json.load(file)["token"]
        _require(re.fullmatch(r"[A-Za-z0-9_.-]+", token))
    return _token_request(method, path, token, body)


def _token_request(method, path, token, body=None, *, success=200):
    _require(re.fullmatch(r"[A-Za-z0-9_.-]+", token))
    connection = HTTPSConnection("api.github.com", timeout=5)
    try:
        connection.request(method, path, body=None if body is None else json.dumps(body), headers={
            "Content-Type": "application/json",
            "Accept": "application/vnd.github+json", "User-Agent": "ai-squad-v2",
            "Authorization": "Bearer " + token, "Cache-Control": "no-cache",
        })
        response = connection.getresponse()
        if response.status == 404:
            raise _NotFound()
        _require(response.status == success and not response.getheader("Link"))
        data = response.read(8_000_001)
        _require(len(data) <= 8_000_000)
        return json.loads(data)
    finally:
        connection.close()


class _ReadBroker:
    """Limit the private broker to the evidence reads used by this repository."""

    MAX_OUTPUT = 1_000_000
    TIMEOUT = 10

    def __init__(self, policy):
        self.repository = policy["repository"]
        self.branch = policy["branch"]
        self.path = Path(policy["credential"])
        self.pin = policy["reader_sha256"]
        _require(self.path.is_absolute() and re.fullmatch(r"[a-f0-9]{64}", self.pin))

    def _allowed_get(self, path):
        owner, _ = self.repository.split("/")
        root = "/repos/" + self.repository
        branch = r"[A-Za-z0-9_-]+/[A-Za-z0-9_-]+-[a-f0-9]{40}"
        if re.fullmatch(r"/users/[a-z0-9][a-z0-9-]{0,38}%5Bbot%5D", path):
            return True
        if path in (root, root + "/branches/" + self.branch,
                    root + "/branches/" + self.branch + "/protection",
                    root + "/rules/branches/" + self.branch):
            return True
        if not path.startswith(root + "/"):
            return False
        suffix = path[len(root):]
        if any(re.fullmatch(pattern, suffix) for pattern in (
            r"/git/commits/[a-f0-9]{40}",
            r"/commits/[a-f0-9]{40}/check-runs\?filter=latest&per_page=100",
            r"/pulls/[1-9][0-9]{0,9}(?:/reviews\?per_page=100)?",
            r"/git/ref/heads/" + branch,
        )):
            return True
        if not suffix.startswith("/pulls?"):
            return False
        query = suffix.removeprefix("/pulls?")
        fields = parse_qs(query, strict_parsing=True, max_num_fields=3)
        head, = fields.get("head", ())
        return (re.fullmatch(re.escape(owner) + ":" + branch, head) is not None
                and query == urlencode({"state": "all", "head": head, "per_page": 100}))

    def _allowed_threads(self, body):
        from .stage import _THREADS

        if (not isinstance(body, dict) or set(body) != {"query", "variables"}
                or body["query"] != _THREADS or not isinstance(body["variables"], dict)):
            return False
        owner, name = self.repository.split("/")
        variables = body["variables"]
        number = variables.get("number")
        return (type(number) is int and 0 < number <= 2_147_483_647
                and variables == {"owner": owner, "name": name, "number": number})

    def _run(self, fd, payload):
        deadline = monotonic() + self.TIMEOUT
        with subprocess.Popen(
            [f"/proc/self/fd/{fd}"], pass_fds=(fd,), cwd="/", env={}, start_new_session=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as process:
            finished = False
            try:
                process.stdin.write(payload)
                process.stdin.close()
                data = bytearray()
                with selectors.DefaultSelector() as readable:
                    readable.register(process.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - monotonic()
                        _require(remaining > 0 and readable.select(remaining))
                        chunk = os.read(process.stdout.fileno(), min(65536, self.MAX_OUTPUT + 1 - len(data)))
                        if not chunk:
                            break
                        data.extend(chunk)
                        _require(len(data) <= self.MAX_OUTPUT)
                _require(process.wait(timeout=max(0, deadline - monotonic())) == 0)
                finished = True
                return bytes(data)
            finally:
                if not finished:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def request(self, method, path, body=None):
        _require(isinstance(path, str) and len(path) <= 512)
        _require((method == "GET" and body is None and self._allowed_get(path))
                 or (method == "POST" and path == "/graphql" and self._allowed_threads(body)))
        payload = json.dumps(dict(repository=self.repository, method=method, path=path, body=body),
                             separators=(",", ":"), allow_nan=False).encode()
        _require(len(payload) <= 4096 and self.path.resolve(strict=True) == self.path)
        with os.fdopen(os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as executable:
            info = os.fstat(executable.fileno())
            _require(stat.S_ISREG(info.st_mode) and info.st_uid in (0, os.getuid())
                     and info.st_mode & stat.S_IXUSR and not info.st_mode & 0o022
                     and 0 < info.st_size <= 1_000_000
                     and sha256(executable.read(1_000_001)).hexdigest() == self.pin)
            executable.seek(0)
            try:
                result = _decode(self._run(executable.fileno(), payload))
            except (subprocess.SubprocessError, RecursionError) as error:
                raise ValueError("read broker failed") from error
        _require(isinstance(result, dict) and set(result) == {"status", "data"}
                 and type(result["status"]) is int)
        data = result["data"]
        if method == "GET" and result["status"] == 404:
            _require(data is None or isinstance(data, dict))
            raise _NotFound()
        _require(result["status"] == 200 and isinstance(data, (dict, list)))
        if path.startswith("/users/"):
            _require(isinstance(data, dict) and data["type"] == "Bot"
                     and data["login"] == path.removeprefix("/users/").removesuffix("%5Bbot%5D") + "[bot]"
                     and _id(data["id"]))
        return data


class GitHubIntegration:
    def __init__(self, policy, *, get=None):
        self.last_reason = None
        self.policy = p = deepcopy(policy)
        _require(re.fullmatch(r"[\w-]+/[\w.-]+", p["repository"], re.ASCII)
                 and p["repository"].split("/")[1] not in (".", "..")
                 and re.fullmatch(r"[\w-][\w.-]*", p["branch"], re.ASCII)
                 and p["project"] and p["generation"] and _id(p["repository_id"]))
        for mapping in (p["reviewers"], p["checks"]):
            _require(isinstance(mapping, dict) and mapping
                     and all(name.strip() and _id(ident) for name, ident in mapping.items()))
        comments = p.get("comment_reviewers", [])
        _require(isinstance(comments, list) and set(comments) <= p["reviewers"].keys())
        self.reader = _ReadBroker(p) if "reader_sha256" in p else None
        _require(get is None or self.reader is None)
        self.get = (lambda path: self.reader.request("GET", path)) if self.reader else (
            get if get is not None else lambda path: _read(path, p["credential"])
        )
        self.root = "/repos/" + p["repository"]
        self.branch = self.root + "/branches/" + p["branch"]

    def _required_checks(self, checks, field):
        _require(isinstance(checks, list)
                 and sorted(c["context"] for c in checks) == sorted(self.policy["checks"]))
        for check in checks:
            app = check[field]
            expected = self.policy["checks"][check["context"]]
            _require(app is None or app == -1 or _id(app) == expected)

    def _rulesets(self):
        rows = self.get(self.root + "/rules/branches/" + self.policy["branch"])
        _require(isinstance(rows, list))
        rules = {}
        for row in rows:
            kind = row["type"]
            _require(kind not in rules and not row.get("bypass_actors"))
            rules[kind] = row
        _require({"deletion", "non_fast_forward", "pull_request", "required_status_checks"}
                 <= rules.keys())
        reviews = rules["pull_request"]["parameters"]
        minimum = reviews["required_approving_review_count"]
        checks = rules["required_status_checks"]["parameters"]
        _require(type(minimum) is int and minimum >= 0
                 and reviews["required_review_thread_resolution"] is True
                 and reviews["dismiss_stale_reviews_on_push"] is True
                 and reviews["require_last_push_approval"] is False
                 and checks["strict_required_status_checks_policy"] is True)
        self._required_checks(checks["required_status_checks"], "integration_id")
        return minimum, fingerprint(rules)

    def _stage(self, frozen):
        state = self.get(self.branch)
        _require(state["name"] == self.policy["branch"] and state["protected"] is True
                 and state["commit"]["sha"] == frozen)
        try:
            protection = self.get(self.branch + "/protection")
        except _NotFound:
            return self._rulesets()
        rules = protection["required_status_checks"]
        _require(protection["enforce_admins"]["enabled"] is True
                 and protection["required_conversation_resolution"]["enabled"] is True
                 and protection["allow_force_pushes"]["enabled"] is False
                 and protection["allow_deletions"]["enabled"] is False
                 and rules["strict"] is True and isinstance(rules["contexts"], list)
                 and sorted(rules["contexts"]) == sorted(self.policy["checks"]))
        self._required_checks(rules["checks"], "app_id")
        reviews = protection["required_pull_request_reviews"]
        minimum = 0 if reviews is None else reviews["required_approving_review_count"]
        _require(type(minimum) is int and minimum >= 0)
        if reviews:
            _require(not any(reviews.get("bypass_pull_request_allowances", {}).values()))
        return minimum, fingerprint(protection)

    def _reviews(self, pull, receipt, ident, principal, author, minimum, merged):
        rows = self.get(pull + "/reviews?per_page=100")
        _require(isinstance(rows, list) and len(rows) < 100)
        latest, seen, review = {}, set(), None
        expected = self.policy["reviewers"][principal]
        for row in rows:
            who = _id(row["user"]["id"])
            _require(_id(row["id"]) not in seen)
            seen.add(row["id"])
            state = row["state"]
            _require(state in ("APPROVED", "COMMENTED", "CHANGES_REQUESTED", "DISMISSED"))
            # Comments never retract a formal request for changes.
            if state != "COMMENTED":
                latest[who] = row
            if who == expected:
                review = row
        _require(review and review["id"] == ident and review["html_url"] == receipt["evidence"]
                 and review["commit_id"] == receipt["revision"]
                 and _time(review["submitted_at"]) <= merged)
        approvals = set()
        for who, item in latest.items():
            _require(item["state"] != "CHANGES_REQUESTED")
            if (item["state"] == "APPROVED" and who != author
                    and item["commit_id"] == receipt["revision"]
                    and _time(item["submitted_at"]) <= merged):
                approvals.add(who)
        _require(len(approvals) >= minimum)
        if receipt.get("attested"):
            _require(review["state"] == "APPROVED" and review["body"] ==
                     f'Technical PASS {receipt["revision"]}\nReservation {receipt["id"]}')
        if review["state"] == "COMMENTED":
            _require(not minimum and principal in self.policy.get("comment_reviewers", [])
                     and review["body"].splitlines()[:2] == [
                         "Technical PASS " + receipt["revision"], "Reservation " + receipt["id"]])
        else:
            _require(expected in approvals)
        return {"id": ident, "account": expected, "state": review["state"],
                "digest": fingerprint(rows)}

    def _checks(self, revision, merged, *, pre_merge):
        result = self.get(f"{self.root}/commits/{revision}/check-runs?filter=latest&per_page=100")
        rows = result["check_runs"]
        _require(isinstance(rows, list) and type(result["total_count"]) is int
                 and result["total_count"] == len(rows) <= 100)
        missing = self.policy["checks"].keys() - {row["name"] for row in rows}
        if missing:
            target = "reviewed PR head" if pre_merge else "protected stage merge"
            self.last_reason = f"Missing required check runs on {target} {revision}: " + ", ".join(sorted(missing))
            raise ValueError(self.last_reason)
        checks = {}
        for row in rows:
            name = row["name"]
            if name not in self.policy["checks"]:
                continue
            completed = _time(row["completed_at"])
            _require(name not in checks and row["head_sha"] == revision
                     and _id(row["app"]["id"]) == self.policy["checks"][name]
                     and row["status"] == "completed" and row["conclusion"] == "success"
                     and (completed <= merged if pre_merge else completed >= merged))
            checks[name] = {"id": _id(row["id"]), "app": row["app"]["id"],
                            "completed": row["completed_at"]}
        _require(checks.keys() == self.policy["checks"].keys()
                 and len({row["id"] for row in checks.values()}) == len(checks))
        return checks

    def integration(self, config, outcome, candidate, review):
        """Return a frozen manifest or None. Never follow a worker-provided URL."""
        self.last_reason = None
        try:
            return self._verify(config, outcome, candidate, review)
        except (OSError, HTTPException, ValueError, LookupError, TypeError, AttributeError):
            if self.last_reason is None:
                self.last_reason = "Protected integration could not be verified"
            return None

    def _context(self, config, outcome, candidate, review):
        p = self.policy
        packet = review["packet"]
        binding = packet["binding"]
        principal = binding["principal"]
        head, base = _sha(candidate), _sha(outcome["revision"])
        _require(all(config[key] == p[key] for key in ("project", "repository", "generation"))
                 and review["project"] == binding["project"] == p["project"]
                 and packet["repository"] == binding["repository"] == p["repository"]
                 and packet["generation"] == p["generation"] and packet["input_revision"] == base
                 and review["outcome"] == outcome["id"] and review["criterion"] == outcome["criterion"]
                 and review["revision"] == head and review["action"] == packet["phase"] == "review"
                 and review["status"] == "pass" and review["native_id"] and review["id"]
                 and principal in p["reviewers"] and binding["verified"] is True
                 and isinstance(binding["capabilities"], list) and "review" in binding["capabilities"]
                 and isinstance(packet["exclude"], list) and packet["exclude"]
                 and principal not in packet["exclude"]
                 and all(review[k] and review[k] == binding[k] for k in ("worker", "session", "lease")))
        url = "https://github.com/" + p["repository"]
        match = re.fullmatch(re.escape(url) + r"/pull/([1-9][0-9]*)#pullrequestreview-([1-9][0-9]*)",
                             review["evidence"])
        _require(match)
        number, ident = map(int, match.groups())
        pull = f"{self.root}/pulls/{number}"
        return principal, head, base, url, number, ident, pull

    def _verify(self, config, outcome, candidate, review):
        p = self.policy
        principal, head, base, url, number, ident, pull = self._context(config, outcome, candidate, review)
        pr = self.get(pull)
        frozen = _sha(pr["merge_commit_sha"])
        merged = _time(pr["merged_at"])
        _require(_id(pr["number"]) == number and pr["merged"] is True and pr["state"] == "closed"
                 and len({head, base, frozen}) == 3 and pr["base"]["ref"] == p["branch"]
                 and pr["base"]["sha"] == base and pr["head"]["sha"] == head)
        for side in ("base", "head"):
            repo = pr[side]["repo"]
            _require(_id(repo["id"]) == p["repository_id"] and repo["full_name"] == p["repository"])
        minimum, protection = self._stage(frozen)
        commit = self.get(f"{self.root}/git/commits/{frozen}")
        source = self.get(f"{self.root}/git/commits/{head}")
        _require(commit["sha"] == frozen and source["sha"] == head
                 and [row["sha"] for row in commit["parents"]] == [base, head]
                 and _sha(source["tree"]["sha"]) == commit["tree"]["sha"])
        approval = self._reviews(pull, review, ident, principal, _id(pr["user"]["id"]), minimum, merged)
        manifest = dict(repository_id=p["repository_id"], branch=p["branch"], pull=number,
                        head=head, baseline=base, frozen=frozen, tree=commit["tree"]["sha"],
                        review=approval, protection=protection,
                        head_checks=self._checks(head, merged, pre_merge=True),
                        frozen_checks=self._checks(frozen, merged, pre_merge=False))
        _require(self._stage(frozen) == (minimum, protection))
        return dict(verified=True, project=p["project"], repository=p["repository"],
                    outcome=outcome["id"], revision=head, review=review["native_id"],
                    checks="pass", protected=True, baseline=base, frozen=frozen,
                    manifest=manifest, digest=fingerprint(manifest), evidence=url + "/commit/" + frozen)
