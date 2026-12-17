"""Isolated GitHub REST readback with no remote connection."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_squad.v2.integration import GitHubIntegration


BASE, HEAD, FROZEN, TREE = (digit * 40 for digit in "1234")
ROOT = "/repos/org/repo"
BRANCH = ROOT + "/branches/stage"
RULES = BRANCH + "/protection"
PULL = ROOT + "/pulls/7"
REVIEWS = PULL + "/reviews?per_page=100"
URL = "https://github.com/org/repo/pull/7#pullrequestreview-10"
MERGE = ROOT + "/git/commits/" + FROZEN
DATED = "2026-01-01T00:00:00Z"


def runs(sha):
    return ROOT + "/commits/" + sha + "/check-runs?filter=latest&per_page=100"


class Integration(unittest.TestCase):
    def setUp(self):
        self.config = dict(repository="org/repo", project="demo", generation="grant")
        self.policy = dict(self.config, repository_id=3, branch="stage", reviewers={"verifier": 4},
                           checks={"build": 5, "lint": 6})
        self.outcome = dict(id="issue", criterion="one", revision=BASE)
        self.binding = dict(project="demo", repository="org/repo", principal="verifier", worker="w",
                            session="fresh", lease="unique", capabilities=["review"], verified=True)
        packet = dict(repository="org/repo", generation="grant", phase="review", input_revision=BASE,
                      binding=self.binding, exclude=["implementer"])
        self.review = dict(project="demo", outcome="issue", criterion="one", revision=HEAD, action="review",
                           worker="w", session="fresh", lease="unique", packet=packet, id="reservation",
                           evidence=URL, native_id="native", status="pass")
        repo = dict(id=3, full_name="org/repo")
        self.responses = {
            PULL: dict(number=7, user=dict(id=8), merged=True, state="closed", merge_commit_sha=FROZEN,
                       merged_at="2026-01-01T00:01:00Z", base=dict(sha=BASE, ref="stage", repo=repo),
                       head=dict(sha=HEAD, repo=repo.copy())),
            BRANCH: dict(name="stage", protected=True, commit=dict(sha=FROZEN)),
            RULES: dict(enforce_admins=dict(enabled=True), allow_force_pushes=dict(enabled=False),
                        allow_deletions=dict(enabled=False),
                        required_conversation_resolution=dict(enabled=True),
                        required_pull_request_reviews=dict(required_approving_review_count=1),
                        required_status_checks=dict(strict=True, contexts=["build", "lint"],
                                                    checks=[dict(context="build", app_id=5),
                                                            dict(context="lint", app_id=6)])),
            REVIEWS: [dict(id=10, html_url=URL, commit_id=HEAD, user=dict(id=4),
                           submitted_at=DATED, state="APPROVED")],
            MERGE: dict(sha=FROZEN, tree=dict(sha=TREE), parents=[dict(sha=BASE), dict(sha=HEAD)]),
            ROOT + "/git/commits/" + HEAD: dict(sha=HEAD, tree=dict(sha=TREE)),
        }
        for sha, start in ((HEAD, 20), (FROZEN, 30)):
            self.responses[runs(sha)] = dict(total_count=2, check_runs=[
                dict(name=name, id=start+i, app=dict(id=app), head_sha=sha, status="completed",
                     conclusion="success", completed_at=DATED if sha == HEAD else "2026-01-01T00:02:00Z")
                for i, (name, app) in enumerate(self.policy["checks"].items())])

    def proof(self, get=None):
        adapter = GitHubIntegration(self.policy, get=get or self.responses.__getitem__)
        return adapter.integration(self.config, self.outcome, HEAD, self.review)

    def test_exact_protected_merge_freezes_distinct_test_revision(self):
        proof = self.proof()
        self.assertEqual(proof, self.proof())
        self.assertEqual(proof["review"], "native")
        self.assertEqual(proof["revision"], HEAD)
        self.assertEqual(proof["frozen"], FROZEN)
        self.assertEqual(proof["baseline"], BASE)
        self.assertEqual(proof["manifest"]["tree"], TREE)
        self.assertEqual(proof["manifest"]["head_checks"]["build"]["id"], 20)
        self.assertEqual(proof["manifest"]["frozen_checks"]["build"]["id"], 30)
        self.responses[runs(FROZEN)]["check_runs"][0]["id"] = 60
        self.assertNotEqual(proof, self.proof())

    def test_crossed_or_stale_review_receipts_fail_before_network(self):
        for item, field, value in [
            (self.config, "generation", "other"), (self.outcome, "revision", HEAD),
            (self.review, "evidence", URL.replace("org", "foreign")),
            (self.review, "revision", BASE), (self.review, "status", "received"),
            (self.review, "outcome", "other"), (self.review, "lease", "old"),
            (self.binding, "verified", 1), (self.binding, "principal", "author"),
            (self.binding, "project", "other"), (self.binding, "capabilities", ["repair"]),
            (self.review["packet"], "exclude", ["verifier"]),
        ]:
            with self.subTest(field=field), patch.dict(item, {field: value}):
                self.assertIsNone(self.proof(lambda _: self.fail("unexpected read")))

    def test_unverified_merge_and_approval_never_pass(self):
        pr, rules, approval = self.responses[PULL], self.responses[RULES], self.responses[REVIEWS][0]
        for record, key, value in [
            (pr, "merged", False), (pr["head"], "sha", BASE), (pr["head"]["repo"], "id", 72),
            (pr["base"], "ref", "other"), (pr["base"], "sha", HEAD),
            (self.responses[BRANCH], "protected", False), (rules["enforce_admins"], "enabled", False),
            (rules["allow_force_pushes"], "enabled", True),
            (rules["required_status_checks"], "strict", False),
            (rules["required_status_checks"], "contexts", ["undiscovered"]),
            (rules["required_status_checks"], "contexts", ["build"]),
            (rules["required_pull_request_reviews"], "required_approving_review_count", 2),
            (approval, "state", "DISMISSED"), (approval, "user", {"id": 6}),
            (approval, "commit_id", BASE), (approval, "submitted_at", "2026-01-01T00:02:00Z"),
            (pr["user"], "id", 4), (self.responses[MERGE]["tree"], "sha", BASE),
            (self.responses[MERGE], "parents", [dict(sha=HEAD), dict(sha=BASE)]),
        ]:
            with self.subTest(field=key, value=value), patch.dict(record, {key: value}):
                self.assertIsNone(self.proof())
        self.responses[REVIEWS].append(dict(approval, id=11, state="CHANGES_REQUESTED"))
        self.assertIsNone(self.proof())

    def test_shared_account_needs_verified_session_and_bound_technical_pass(self):
        approval = self.responses[REVIEWS][0]
        self.responses[PULL]["user"]["id"] = 4
        approval.update(state="COMMENTED", body=f"Technical PASS {HEAD}\nReservation reservation")
        self.policy["comment_reviewers"] = ["verifier"]
        self.assertIsNone(self.proof())  # cannot satisfy a formal approval requirement
        self.responses[RULES]["required_pull_request_reviews"] = None
        self.assertEqual(self.proof()["manifest"]["review"]["state"], "COMMENTED")
        for record, key, value in [
            (self.review, "session", "recycled"), (self.review, "id", "other"),
            (approval, "body", f"Technical PASS {BASE}\nReservation reservation"),
            (self.policy, "comment_reviewers", []),
        ]:
            with self.subTest(field=key), patch.dict(record, {key: value}):
                self.assertIsNone(self.proof())

        self.responses[REVIEWS].insert(0, dict(approval, id=9, state="CHANGES_REQUESTED"))
        self.assertIsNone(self.proof())

    def test_current_unambiguous_success_on_both_revisions(self):
        for sha in (HEAD, FROZEN):
            response = self.responses[runs(sha)]
            run = response["check_runs"][0]
            for key, value in [
                ("status", "pending"), ("conclusion", "neutral"), ("conclusion", "skipped"),
                ("conclusion", "failure"), ("head_sha", BASE), ("app", {"id": 99}),
                ("name", "lint"), ("completed_at", None), ("id", response["check_runs"][1]["id"]),
                ("completed_at", DATED if sha == FROZEN else "2026-01-01T00:02:00Z"),
            ]:
                with self.subTest(sha=sha, field=key), patch.dict(run, {key: value}):
                    self.assertIsNone(self.proof())
            with patch.dict(response, total_count=3):
                self.assertIsNone(self.proof())
            with patch.dict(response, total_count=1, check_runs=[run]):
                self.assertIsNone(self.proof())

    def test_pr_only_checks_do_not_attest_to_the_stage_merge(self):
        self.responses[runs(FROZEN)] = dict(total_count=0, check_runs=[])
        adapter = GitHubIntegration(self.policy, get=self.responses.__getitem__)
        self.assertIsNone(adapter.integration(self.config, self.outcome, HEAD, self.review))
        self.assertEqual(adapter.last_reason,
                         f"Missing required check runs on protected stage merge {FROZEN}: build, lint")

    def test_changed_stage_and_incomplete_reads_hold(self):
        snapshots = iter([self.responses[BRANCH], dict(self.responses[BRANCH], commit=dict(sha=BASE))])
        self.assertIsNone(self.proof(lambda path: next(snapshots) if path == BRANCH else self.responses[path]))
        self.assertIsNone(self.proof(lambda _: {}))

        def timeout(_):
            raise TimeoutError()

        self.assertIsNone(self.proof(timeout))

    @patch("ai_squad.v2.integration.HTTPSConnection")
    def test_rulesets_require_all_equivalent_controls_after_classic_404(self, connection):
        reviews = dict(required_approving_review_count=0, required_review_thread_resolution=True,
                       dismiss_stale_reviews_on_push=True, require_last_push_approval=False)
        checks = dict(strict_required_status_checks_policy=True, required_status_checks=[
            dict(context="build", integration_id=5), dict(context="lint", integration_id=6)])
        rows = [dict(type="deletion"), dict(type="non_fast_forward"),
                dict(type="pull_request", parameters=reviews),
                dict(type="required_status_checks", parameters=checks)]
        path = ROOT + "/rules/branches/stage"
        self.responses[path] = rows
        response = connection.return_value.getresponse.return_value
        response.getheader.return_value = None
        status = 404

        def fetch():
            key = connection.return_value.request.call_args.args[1]
            response.status = status if key == RULES else 200
            response.read.return_value = json.dumps(self.responses[key]).encode()
            return response

        connection.return_value.getresponse.side_effect = fetch
        with TemporaryDirectory() as folder:
            credential = Path(folder) / "reader"
            credential.write_text(json.dumps({"token": "fixture"}))
            credential.chmod(0o600)
            adapter = GitHubIntegration(dict(self.policy, credential=str(credential)))
            args = (self.config, self.outcome, HEAD, self.review)
            self.assertTrue(adapter.integration(*args)["verified"])
            for record, field, value in [
                (self.responses, path, []), (self.responses, path, rows[1:]),
                (self.responses, path, rows[0:1] + rows[2:]), (self.responses, path, rows + rows),
                (reviews, "required_review_thread_resolution", False),
                (reviews, "dismiss_stale_reviews_on_push", False),
                (reviews, "require_last_push_approval", True),
                (checks, "strict_required_status_checks_policy", False),
                (checks["required_status_checks"][0], "integration_id", 7),
            ]:
                with self.subTest(field=field), patch.dict(record, {field: value}):
                    self.assertIsNone(adapter.integration(*args))
            status = 403
            self.assertIsNone(adapter.integration(*args))

    @patch("ai_squad.v2.integration.HTTPSConnection")
    def test_private_reader_get_only_no_redirect_or_token_disclosure(self, connection):
        with TemporaryDirectory() as folder:
            credential = Path(folder) / "reader"
            credential.write_text(json.dumps({"token": "isolated-reader"}))
            credential.chmod(0o600)
            self.policy["credential"] = str(credential)
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.getheader.return_value = None

            def read(_):
                method, path = connection.return_value.request.call_args.args
                self.assertEqual(method, "GET")
                return json.dumps(self.responses[path]).encode()

            response.read.side_effect = read
            adapter = GitHubIntegration(self.policy)
            args = (self.config, self.outcome, HEAD, self.review)
            proof = adapter.integration(*args)
            self.assertEqual(proof, self.proof())
            self.assertNotIn("isolated-reader", json.dumps(proof))
            connection.assert_called_with("api.github.com", timeout=5)
            connection.reset_mock()
            response.status = 302
            self.assertIsNone(adapter.integration(*args))
            self.assertEqual(connection.call_count, 1)
            credential.chmod(0o644)
            self.assertIsNone(adapter.integration(*args))
            self.assertEqual(connection.call_count, 1)
