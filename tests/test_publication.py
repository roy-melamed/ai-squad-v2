from copy import deepcopy
import base64
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from ai_squad.v2.integration import _NotFound
from ai_squad.v2.publication import Publisher, _hash


class Remote:
    root = "/repos/example/repo"
    branch = root + "/branches/stage"
    policy = dict(project="demo", repository="example/repo", generation="generation", repository_id=11,
                  branch="stage", reviewers={"reviewer": 40})

    def __init__(self, base, base_tree, head, tree):
        self.base, self.base_tree, self.head, self.tree = base, base_tree, head, tree
        self.policy = dict(self.policy)
        self.repo = dict(id=11, full_name="example/repo", default_branch="main",
                         archived=False, disabled=False)
        self.actor = 50
        self.writer_repos = [self.repo]
        self.commit_sha = head
        self.ref = self.pr = None
        self.writes = []
        self.events = []
        self.loss = None
        self.stage = base

    def _stage(self, rev):
        if rev != self.stage:
            raise ValueError("changed stage")
        return 1, "protection"

    def get(self, path):
        if path == self.root:
            return self.repo
        if path == self.root + "/git/commits/" + self.base:
            return dict(sha=self.base, tree=dict(sha=self.base_tree))
        if path == self.root + "/git/commits/" + self.head:
            return dict(sha=self.head, tree=dict(sha=self.tree), parents=[dict(sha=self.base)])
        if path.startswith(self.root + "/git/ref/heads/"):
            if self.ref is None:
                raise _NotFound()
            return self.ref
        if path.startswith(self.root + "/pulls?"):
            return [] if self.pr is None else [dict(number=7)]
        if path == self.root + "/pulls/7":
            return self.pr
        raise AssertionError(path)

    def request(self, method, path, credential, body=None):
        if method == "GET":
            if path == "/user":
                return dict(id=self.actor, type="User")
            if path.startswith("/user/repos?"):
                return self.writer_repos
            assert path == self.root
            return dict(self.repo, permissions=dict(push=True, admin=False))
        assert method == "POST"
        endpoint = path.removeprefix(self.root)
        assert self.events[-2:] == ["current", "permit"]
        self.events.append(endpoint)
        self.writes.append((endpoint, deepcopy(body)))
        if endpoint == "/git/blobs":
            answer = dict(sha=_hash("blob", base64.b64decode(body["content"])))
        elif endpoint == "/git/trees":
            answer = dict(sha=self.tree)
        elif endpoint == "/git/commits":
            self.commit = body
            answer = dict(sha=self.commit_sha)
        elif endpoint == "/git/refs":
            assert self.ref is None
            self.ref = dict(ref=body["ref"], object=dict(type="commit", sha=body["sha"], url="fixture"))
            answer = self.ref
        elif endpoint == "/pulls":
            assert self.pr is None
            url = "https://github.com/example/repo/pull/7"
            self.pr = dict(number=7, html_url=url, title=body["title"], body=body["body"],
                           state="open", merged=False, draft=False, user=dict(id=self.actor),
                           head=dict(ref=body["head"], sha=self.head, repo=self.repo),
                           base=dict(ref=body["base"], sha=self.base, repo=self.repo))
            answer = self.pr
        else:
            raise AssertionError(endpoint)
        if self.loss == endpoint:
            raise TimeoutError("fixture response lost")
        return answer


class PublicationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.repair_id = "c" * 64
        key = sha256(("candidate:" + self.repair_id).encode()).hexdigest()
        checkouts = root / "checkouts"
        self.checkout = checkouts / key
        checkouts.mkdir(mode=0o700)
        self.checkout.mkdir(mode=0o700)
        self.git("init", "-q", "--template=")
        self.git("config", "user.name", "Local repair worker")
        self.git("config", "user.email", f"repair-{key[:16]}@workers.invalid")
        self.git("remote", "add", "origin", "https://github.com/example/repo.git")
        (self.checkout / "source.py").write_text("original = True\n")
        (self.checkout / "other.py").write_text("unchanged = True\n")
        self.git("add", "source.py", "other.py")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        (self.checkout / "source.py").write_text("original = False\n")
        self.git("add", "source.py")
        self.git("commit", "-qm", "Package authorized local repair " + key)
        self.head = self.git("rev-parse", "HEAD")
        self.remote = Remote(self.base, self.git("rev-parse", self.base + "^{tree}"),
                             self.head, self.git("rev-parse", "HEAD^{tree}"))
        self.engine = dict(project="demo", repository="example/repo", generation="generation")
        self.worker = dict(project="demo", repository="example/repo", worker="repairer", principal="builder",
                           verified=True, capabilities=["repair"], session="session", lease="lease")
        repair = dict(id=self.repair_id, project="demo", outcome="DEMO-1", criterion="criterion",
                      revision=self.base, worker="repairer", action="repair", status="pass",
                      candidate=self.head, evidence="fixture-local-evidence", native_id="native",
                      session="session", lease="lease", packet=dict(
                          repository="example/repo", generation="generation", operation="repair",
                          phase="repair", input_revision=self.base, binding=self.worker))
        self.job = dict(id="e" * 64, project="demo", outcome="DEMO-1", criterion="criterion",
                        revision=self.head, worker="publication", action="publish",
                        packet=dict(repository="example/repo", generation="generation",
                                    input_revision=self.base, repair=repair))
        self.record = checkouts / (".repair-" + self.head)
        self.record.write_text(json.dumps(dict(
            scope=dict(project="demo", outcome="DEMO-1", criterion="criterion"),
            generation="generation", evidence=repair["evidence"], provision=key,
        )))
        self.record.chmod(0o600)
        self.scanner = root / "scanner"
        self.scan_source = f"""#!{sys.executable}
import hashlib, json, sys
data = json.load(sys.stdin)
raw = json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
print(json.dumps(dict(approved=True, digest=hashlib.sha256(raw).hexdigest())))
"""
        self.scanner.write_text(self.scan_source)
        self.scanner.chmod(0o700)
        reader, writer = root / "reader.json", root / "writer.json"
        for path in (reader, writer):
            path.write_text("{}")
            path.chmod(0o600)
        self.remote.policy["credential"] = str(reader)
        self.policy = dict(author=50, credential=str(writer), checkouts=str(checkouts),
                           credential_sha256=sha256(writer.read_bytes()).hexdigest(),
                           scanner=dict(path=str(self.scanner), sha256=sha256(self.scanner.read_bytes()).hexdigest()),
                           routes={"DEMO-1": dict(base=self.base, criterion="criterion", prefix="work/repair-",
                                                  worker="repairer", principal="builder",
                                                  paths=["source.py"], max_bytes=1000)})
        self.authorized = True

    def git(self, *args):
        env = {**os.environ, "GIT_AUTHOR_DATE": "2026-01-01T12:00:00+00:00",
               "GIT_COMMITTER_DATE": "2026-01-01T12:00:00+00:00", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": os.devnull}
        return subprocess.check_output(["/usr/bin/git", *args], cwd=self.checkout, env=env, text=True).strip()

    def publisher(self):
        def allowed(job):
            self.assertEqual(job, self.job)
            self.remote.events.append("permit")
            return self.authorized

        return Publisher(self.remote, self.engine, self.policy, allowed, request=self.remote.request)

    def current(self):
        self.remote.events.append("current")
        return True

    def test_api_message_reconstructs_exact_local_commit(self):
        raw = subprocess.check_output(["/usr/bin/git", "cat-file", "commit", self.head], cwd=self.checkout)
        headers, message = raw.split(b"\n\n", 1)
        self.publisher().submit(self.job, self.current)
        sent = self.remote.commit["message"].encode()
        self.assertEqual(sent, message)
        self.assertTrue(sent.endswith(b"\n"))
        self.assertEqual(_hash("commit", headers + b"\n\n" + sent), self.head)
        self.assertNotEqual(_hash("commit", headers + b"\n\n" + sent.rstrip(b"\n")), self.head)

    def test_exact_new_branch_pr_and_readback(self):
        publisher = self.publisher()
        self.assertTrue(publisher.ready(self.job))
        self.assertEqual(self.remote.writes, [])
        result = publisher.submit(self.job, self.current)
        self.assertEqual(result, dict(self.job, status="pass", native_id="7",
                                      evidence="https://github.com/example/repo/pull/7"))
        self.assertEqual([k for k, _ in self.remote.writes],
                         ["/git/blobs", "/git/trees", "/git/commits", "/git/refs", "/pulls"])
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.publisher().readback(self.job), result)
        with self.assertRaises(ValueError):
            self.publisher().submit(self.job, self.current)
        self.assertEqual(len(self.remote.writes), 5)

    def test_lost_pr_response_is_reconciled_by_readback(self):
        self.remote.loss = "/pulls"
        with self.assertRaises(TimeoutError):
            self.publisher().submit(self.job, self.current)
        self.assertEqual(self.publisher().readback(self.job)["native_id"], "7")
        self.assertEqual(len(self.remote.writes), 5)

    def test_uncertain_ref_does_not_open_pr_or_resume(self):
        self.remote.loss = "/git/refs"
        with self.assertRaises(TimeoutError):
            self.publisher().submit(self.job, self.current)
        self.assertIsNone(self.publisher().readback(self.job))
        with self.assertRaises(ValueError):
            self.publisher().submit(self.job, self.current)
        self.assertEqual([name for name, _ in self.remote.writes].count("/git/refs"), 1)
        self.assertIsNone(self.remote.pr)

    def test_scanner_revocation_and_crossed_worker_fail_closed(self):
        crossed = deepcopy(self.job)
        crossed["packet"]["repair"]["session"] = "different"
        self.assertFalse(self.publisher().ready(crossed))
        self.scanner.write_text(self.scan_source.replace("approved=True", "approved=False"))
        self.policy["scanner"]["sha256"] = sha256(self.scanner.read_bytes()).hexdigest()
        self.assertTrue(self.publisher().ready(self.job))
        with self.assertRaises(ValueError):
            self.publisher().submit(self.job, self.current)
        self.assertEqual(self.remote.writes, [])
        self.scanner.write_text(self.scan_source)
        self.policy["scanner"]["sha256"] = sha256(self.scanner.read_bytes()).hexdigest()
        self.authorized = False
        with self.assertRaises(ValueError):
            self.publisher().submit(self.job, self.current)
        self.assertEqual(self.remote.writes, [])

    def test_stage_writer_limits_and_dirty_input_rejected(self):
        self.remote.actor = 99
        self.assertFalse(self.publisher().ready(self.job))
        self.remote.actor = 50
        credential = Path(self.policy["credential"])
        credential.write_text('{"changed":true}')
        self.assertFalse(self.publisher().ready(self.job))
        credential.write_text("{}")
        self.remote.stage = self.head
        self.assertFalse(self.publisher().ready(self.job))
        self.remote.stage = self.base
        self.policy["routes"]["DEMO-1"]["max_bytes"] = 1
        self.assertFalse(self.publisher().ready(self.job))
        self.policy["routes"]["DEMO-1"]["max_bytes"] = 1000
        (self.checkout / "other.py").write_text("changed = True\n")
        self.assertFalse(self.publisher().ready(self.job))
        self.assertEqual(self.remote.writes, [])

    def test_wrong_commit_sha_and_authority_revocation_prevent_reference_creation(self):
        self.remote.commit_sha = "f" * 40
        with self.assertRaises(ValueError):
            self.publisher().submit(self.job, self.current)
        self.assertEqual([endpoint for endpoint, _ in self.remote.writes],
                         ["/git/blobs", "/git/trees", "/git/commits"])
        self.assertIsNone(self.remote.ref)

    def test_rechecks_current_and_writer_scope_at_effect_boundaries(self):
        self.remote.writer_repos.append(dict(id=12, full_name="foreign/repo"))
        self.assertFalse(self.publisher().ready(self.job))
        self.remote.writer_repos.pop()

        def current():
            self.current()
            return not self.remote.writes

        with self.assertRaises(ValueError):
            self.publisher().submit(self.job, current)
        self.assertEqual([endpoint for endpoint, _ in self.remote.writes], ["/git/blobs"])
        self.assertIsNone(self.remote.ref)

    def test_readback_rejects_wrong_pr_side_and_metadata(self):
        publisher = self.publisher()
        publisher.submit(self.job, self.current)
        self.remote.pr["head"]["repo"] = {"id": 12, "full_name": "foreign/repo"}
        with self.assertRaises(ValueError):
            publisher.readback(self.job)
        self.assertEqual(len(self.remote.writes), 5)
