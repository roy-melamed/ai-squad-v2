"""Only local GitHub, Jira and worker doubles."""
from copy import deepcopy
import unittest
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from hashlib import sha256
import json
from unittest.mock import patch

import test_delivery as loop
from ai_squad.v2.stage import policy_read
import test_integration as data
from ai_squad.v2.integration import GitHubIntegration
from ai_squad.v2.stage import ProtectedStage


class Gates(unittest.TestCase):
    def setUp(self):
        f = data.Integration()
        f.setUp()
        self.f = f
        self.responses = f.responses
        f.responses[data.RULES]["required_pull_request_reviews"]["dismiss_stale_reviews"] = True
        self.pr = f.responses[data.PULL]
        self.pr.update(merged=False, state="open", mergeable=True, mergeable_state="clean", draft=False)
        self.pr["head"]["ref"] = "work/fix-" + data.HEAD
        f.responses[data.BRANCH]["commit"]["sha"] = data.BASE
        f.responses[data.ROOT] = dict(id=3, full_name="org/repo", default_branch="main", allow_merge_commit=True)
        f.responses[data.ROOT + "/git/commits/" + data.HEAD]["parents"] = [dict(sha=data.BASE)]
        f.policy["credential"] = "read"
        self.git = GitHubIntegration(f.policy, get=f.responses.__getitem__)
        self.guard = dict(id=11, target="branch", source="org/repo", source_type="Repository",
                          enforcement="active", rules=[dict(type="update")],
                          conditions=dict(ref_name=dict(include=["~ALL"], exclude=["refs/heads/stage"])),
                          bypass_actors=[dict(actor_type="RepositoryRole", actor_id=5, bypass_mode="always")])
        # The ordinary reader omits the privileged bypass list.
        f.responses[data.ROOT + "/rulesets/11"] = {k:v for k,v in self.guard.items() if k != "bypass_actors"}
        reader = patch("ai_squad.v2.stage.policy_read", lambda pin, repo, ident: self.guard)
        reader.start()
        self.addCleanup(reader.stop)
        self.policy = dict(author=8, credential="key", app_identity={}, destination_ruleset=11, ruleset_reader={},
                           routes=dict(issue=dict(criterion="one", base=data.BASE, prefix="work/fix-")))
        self.permitted = True
        self.stage = ProtectedStage(self.git, f.config, self.policy, lambda _: self.permitted, request=self.api,
                                    credential=lambda *args, **kwargs: "write", put=self.api)
        self.job = dict(project="demo", action="stage", worker="integration", outcome="issue", criterion="one",
                        revision=data.HEAD, packet=dict(generation="grant", repository="org/repo",
                                                        input_revision=data.BASE, review=f.review))
        self.decision = dict(baseRefOid=data.BASE, headRefOid=data.HEAD, reviewDecision="APPROVED",
                             reviewThreads=dict(pageInfo=dict(hasNextPage=False), nodes=[dict(isResolved=True)]))
        self.writes = []

    def api(self, method, path, credential, body):
        if method == "POST":
            self.assertEqual((path, credential), ("/graphql", "read"))
            return dict(data=dict(repository=dict(databaseId=3, pullRequest=self.decision)))
        self.writes.append((method, path, credential, body))
        self.pr.update(merged=True, state="closed")
        self.responses[data.BRANCH]["commit"]["sha"] = data.FROZEN
        return dict(merged=True)

    def test_exact_head_and_protected_frozen_readback(self):
        self.assertTrue(self.stage.ready(self.job))
        self.assertFalse(self.writes)
        receipt = self.stage.submit(self.job, lambda: True)
        self.assertEqual(self.writes, [("PUT", data.PULL + "/merge", "write",
                                        dict(sha=data.HEAD, merge_method="merge"))])
        self.assertEqual(receipt["native_id"], data.FROZEN)
        self.assertEqual(receipt, self.stage.readback(self.job))
        self.assertFalse(self.stage.ready(self.job))
        self.responses[data.runs(data.FROZEN)]["check_runs"][0]["conclusion"] = "failure"
        self.assertIsNone(self.stage.readback(self.job))

    def test_approval_history_scope_and_checks_reread_at_submission(self):
        rules = self.responses[data.RULES]
        for record, field, changed in (
            (self.pr, "draft", True), (self.pr["head"], "ref", "main"),
            (self.pr["base"], "sha", data.FROZEN), (self.pr["user"], "id", 4),
            (self.responses[data.ROOT], "default_branch", "stage"),
            (rules["required_pull_request_reviews"], "required_approving_review_count", 0),
            (self.responses[data.REVIEWS][0], "state", "DISMISSED"),
            (self.responses[data.REVIEWS][0], "state", "COMMENTED"),
            (self.responses[data.REVIEWS][0], "commit_id", data.FROZEN),
            (self.responses[data.runs(data.HEAD)]["check_runs"][0], "conclusion", "failure"),
            (self.decision["reviewThreads"]["nodes"][0], "isResolved", False),
            (self.decision["reviewThreads"]["pageInfo"], "hasNextPage", True),
            (self.decision, "reviewDecision", "REVIEW_REQUIRED"),
            (self.job["packet"], "generation", "other"),
        ):
            self.assertTrue(self.stage.ready(self.job))
            with self.subTest(field=field), patch.dict(record, {field: changed}):
                self.assertFalse(self.stage.ready(self.job))
                with self.assertRaises(ValueError):
                    self.stage.submit(self.job, lambda: True)
        for self.permitted, current in ((True, False), (False, True)):
            with self.assertRaises(ValueError):
                self.stage.submit(self.job, lambda: current)
        self.assertFalse(self.writes)

    def test_retarget_and_changed_destination_guard_block_merge(self):
        def retarget():
            self.pr["base"]["ref"] = "main"
            return True

        self.assertTrue(self.stage.ready(self.job))
        with self.assertRaises(ValueError):
            self.stage.submit(self.job, retarget)
        self.assertFalse(self.writes)
        self.pr["base"]["ref"] = "stage"
        for change in (dict(enforcement="evaluate"), dict(source="other/repo"),
                       dict(bypass_actors=[dict(actor_type="Integration", actor_id=8, bypass_mode="always")]),
                       dict(conditions=dict(ref_name=dict(include=["~DEFAULT_BRANCH"], exclude=[]))),
                       dict(rules=[dict(type="deletion")]), dict(bypass_actors=None)):
            with patch.dict(self.guard, change):
                self.assertFalse(self.stage.ready(self.job))
        self.assertFalse(self.writes)

    def test_no_write_when_reader_omits_privileged_list(self):
        with patch.dict(self.guard) as guard:
            del guard["bypass_actors"]
            self.assertFalse(self.stage.ready(self.job))
        self.assertFalse(self.writes)

    def test_retarget_after_final_read_is_rejected_by_server(self):
        def server(method, path, credential, body):
            self.pr["base"]["ref"] = "main"
            ref = "refs/heads/" + self.pr["base"]["ref"]
            rules = self.guard["conditions"]["ref_name"]
            if ("~ALL" in rules["include"] and ref not in rules["exclude"]
                    and not any(a["actor_type"] == "Integration" for a in self.guard["bypass_actors"])):
                raise PermissionError("repository update restriction")
            self.fail("non-stage write accepted")

        self.stage.put = server
        with self.assertRaises(PermissionError):
            self.stage.submit(self.job, lambda: True)
        self.assertFalse(self.writes)
        self.assertIsNone(self.stage.readback(self.job))

    def test_stage_moved_during_final_authorization(self):
        def change():
            self.responses[data.BRANCH]["commit"]["sha"] = data.FROZEN
            return True

        self.assertTrue(self.stage.ready(self.job))
        with self.assertRaises(ValueError):
            self.stage.submit(self.job, change)
        self.assertFalse(self.writes)

    def test_stage_changed_on_server_after_last_read(self):
        def server(method, path, credential, body):
            if method == "POST":
                return self.api(method, path, credential, body)
            self.responses[data.BRANCH]["commit"]["sha"] = data.FROZEN
            rules = self.responses[data.RULES]
            head = self.responses[data.ROOT + "/git/commits/" + body["sha"]]
            if rules["required_status_checks"]["strict"] and head["parents"][0]["sha"] != data.FROZEN:
                raise PermissionError("behind protected base")
            self.fail("unsafe merge attempted")

        self.stage.put = server
        with self.assertRaises(PermissionError):
            self.stage.submit(self.job, lambda: True)
        self.assertIsNone(self.stage.readback(self.job))
        self.assertFalse(self.writes)

    def test_no_comment_reviewer_or_default_branch(self):
        for field, value in (("branch", "main"), ("comment_reviewers", ["verifier"])):
            with patch.dict(self.git.policy, {field: value}), self.assertRaises(ValueError):
                ProtectedStage(self.git, self.f.config, self.policy, lambda _: True)


class Restart(unittest.TestCase):
    def test_merge_response_lost_readback_only_then_single_retest(self):
        f = loop.DeliveryTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        attempts = []
        proven = False

        class Transport:
            def ready(self, job):
                return True

            def submit(self, job, current):
                if current() and job in f.ledger.pending():
                    attempts.append(deepcopy(job))
                raise TimeoutError()

            def readback(self, job):
                if proven:
                    return loop.receipt(job, verified=True, protected=True, baseline="base",
                                        native_id="frozen-" + job["revision"], digest=None)

        f.checks.stage = Transport()
        for _ in range(20):
            f.scan()
        self.assertEqual(len(attempts), 1)
        self.assertFalse(any(job["action"] == "test" for job in f.worker.calls))
        proven = True
        f.until("acceptance")
        for _ in range(4):
            f.scan()
        self.assertEqual(len(attempts), 1)
        self.assertEqual([job["action"] for job in f.worker.calls if job["action"] in
                          ("assess", "repair", "review", "test")], ["assess", "repair", "review", "test"])


class PolicyReader(unittest.TestCase):
    def test_pinned_reader_requires_complete_bypass_evidence(self):
        with TemporaryDirectory() as directory:
            executable = Path(directory).resolve() / "verify"
            def install(row):
                executable.write_text(f"#!{sys.executable} -I\nimport sys\nassert sys.argv[1:] == ['org/repo','9']\nprint({json.dumps(row)!r})\n")
                executable.chmod(0o700)
                return dict(executable=str(executable), sha256=sha256(executable.read_bytes()).hexdigest())

            row = dict(id=9, source="org/repo", source_type="Repository")
            pin = install(row)
            with self.assertRaises(KeyError):
                policy_read(pin, "org/repo", 9)
            row["bypass_actors"] = []
            changed = install(row)
            with self.assertRaises(ValueError):
                policy_read(pin, "org/repo", 9)
            self.assertEqual(row, policy_read(changed, "org/repo", 9))
