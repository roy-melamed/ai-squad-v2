"""Exercise the read broker without GitHub or a private credential."""
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from ai_squad.v2.integration import GitHubIntegration, _NotFound
from ai_squad.v2.stage import ProtectedStage, _THREADS

import test_stage as stage_fixture


ROOT = "/repos/org/repo"
HEAD = "a" * 40
REF = "work/fix-" + HEAD
PULL_QUERY = "/pulls?state=all&head=org%3Awork%2Ffix-" + HEAD + "&per_page=100"


class ReaderTests(TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()
        self.executable = self.root / "reader"
        self.policy = dict(project="demo", repository="org/repo", repository_id=3, generation="grant",
                           branch="stage", reviewers={"reviewer": 4}, checks={"ci": 5})

    def script(self, code, policy=None):
        code = f"#!{sys.executable} -I\nimport json, os, sys, time\n" + code
        self.executable.write_text(code)
        self.executable.chmod(0o700)
        return GitHubIntegration(dict(policy or self.policy, credential=str(self.executable),
                                      reader_sha256=sha256(self.executable.read_bytes()).hexdigest()))

    def test_allowlisted_requests_are_exact_and_secret_free(self):
        git = self.script("""
request = json.load(sys.stdin)
assert set(request) == {"repository", "method", "path", "body"}
assert request["repository"] == "org/repo"
assert os.getcwd() == "/" and len(sys.argv) == 1 and "GITHUB_TOKEN" not in os.environ
print(json.dumps({"status": 200, "data": request}))
""")
        paths = ("", "/branches/stage", "/branches/stage/protection", "/rules/branches/stage",
                 "/pulls/17", "/pulls/17/reviews?per_page=100", PULL_QUERY, "/git/ref/heads/" + REF,
                 f"/git/commits/{HEAD}", f"/commits/{HEAD}/check-runs?filter=latest&per_page=100")
        with mock.patch.dict("os.environ", {"GITHUB_TOKEN": "fixture-secret"}):
            for suffix in paths:
                with self.subTest(suffix=suffix):
                    self.assertEqual(git.get(ROOT + suffix),
                                     dict(repository="org/repo", method="GET", path=ROOT + suffix, body=None))
            body = dict(query=_THREADS, variables=dict(owner="org", name="repo", number=17))
            self.assertEqual(git.reader.request("POST", "/graphql", body),
                             dict(repository="org/repo", method="POST", path="/graphql", body=body))

    def test_rejects_wrong_repositories_writes_and_changed_queries_before_launch(self):
        git = self.script("raise RuntimeError('must not spawn')\n")
        query = dict(query=_THREADS, variables=dict(owner="org", name="repo", number=17))
        attempts = [
            ("GET", "/repos/other/repo", None), ("GET", ROOT + "/../org/repo", None),
            ("GET", ROOT + "/branches/stage?bypass=1", None),
            ("GET", ROOT + PULL_QUERY.replace("org%3A", "foreign%3A"), None),
            ("GET", ROOT + PULL_QUERY + "&page=2", None),
            ("GET", ROOT + "/git/ref/heads/stage", None), ("GET", "/users/alice", None),
            ("GET", ROOT, {"body": "unexpected"}), ("POST", ROOT + "/pulls", {}),
            ("PUT", ROOT + "/pulls/17/merge", {}), ("DELETE", ROOT + "/git/ref/heads/" + REF, None),
            ("POST", "/graphql", {**query, "query": "mutation { anything }"}),
            ("POST", "/graphql", {**query, "query": _THREADS + " "}),
            ("POST", "/graphql", {**query, "variables": {"owner": "other", "name": "repo", "number": 17}}),
            ("POST", "/graphql", {**query, "variables": {**query["variables"], "number": True}}),
            ("POST", "/graphql", {**query, "variables": {**query["variables"], "alias": "other"}}),
        ]
        with mock.patch("ai_squad.v2.integration.subprocess.Popen") as spawn:
            for method, path, body in attempts:
                with self.subTest(method=method, path=path), self.assertRaises(ValueError):
                    git.reader.request(method, path, body)
            spawn.assert_not_called()

    def test_bot_identity_must_match_requested_login(self):
        git = self.script('print(json.dumps(dict(status=200, data=dict(id=9, login="app[bot]", type="Bot"))))')
        self.assertEqual(git.get("/users/app%5Bbot%5D")["id"], 9)
        with self.assertRaises(ValueError):
            git.get("/users/other%5Bbot%5D")

    def test_rest_404_only_and_reject_malformed_envelopes(self):
        git = self.script('print(json.dumps(dict(status=404, data={"message": "Not Found"})))')
        with self.assertRaises(_NotFound):
            git.get(ROOT + "/branches/stage/protection")
        with self.assertRaises(ValueError):
            git.reader.request("POST", "/graphql",
                               dict(query=_THREADS, variables=dict(owner="org", name="repo", number=1)))
        for raw in ("{}", '{"status":200,"data":{},"extra":true}',
                    '{"status":404,"data":{},"status":200}', '{"status":"200","data":{}}',
                    '{"status":403,"data":{}}', '{"status":302,"data":{}}',
                    '{"status":404,"data":true}', '{"status":200,"data":{"num":NaN}}',
                    '{"status":200,"data":null}', "not JSON"):
            with self.subTest(raw=raw):
                git = self.script(f"print({raw!r})")
                with self.assertRaises(ValueError):
                    git.get(ROOT)

    def test_pin_permissions_nonzero_timeout_and_output_bound(self):
        git = self.script('print(\'{"status":200,"data":{}}\')')
        self.executable.chmod(0o722)
        with self.assertRaises(ValueError):
            git.get(ROOT)
        self.executable.chmod(0o700)
        self.executable.write_text(self.executable.read_text() + "\n")
        with self.assertRaises(ValueError):
            git.get(ROOT)
        for code, field, limit in (("time.sleep(2)", "TIMEOUT", .05),
                                   ("print('x' * 10000)", "MAX_OUTPUT", 128),
                                   ("raise SystemExit(2)", "TIMEOUT", 2)):
            with self.subTest(code=code):
                git = self.script(code)
                with mock.patch.object(git.reader, field, limit), self.assertRaises(ValueError):
                    git.get(ROOT)

    def test_real_stage_read_path_uses_broker_for_graphql_and_rest(self):
        fixture = stage_fixture.Gates()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        discussion = dict(data=dict(repository=dict(databaseId=3, pullRequest=fixture.decision)))
        git = self.script(f"""
request = json.load(sys.stdin)
if request["method"] == "POST":
    assert request["path"] == "/graphql"
    assert request["body"] == {dict(query=_THREADS, variables=dict(owner="org", name="repo", number=17))!r}
    data = {discussion!r}
else:
    data = {fixture.responses!r}[request["path"]]
print(json.dumps(dict(status=200, data=data)))
""", fixture.f.policy)
        # Scope derives the exact query number from the supplied native review.
        number = int(stage_fixture.data.PULL.rsplit("/", 1)[-1])
        if number != 17:
            updated = self.executable.read_text().split("\n", 2)[2].replace("'number': 17", f"'number': {number}")
            git = self.script(updated, fixture.f.policy)
        stage = ProtectedStage(git, fixture.f.config, fixture.policy, lambda _: True,
                               request=mock.Mock(side_effect=AssertionError("legacy transport selected")))
        self.assertTrue(stage.ready(fixture.job))
        stage.request.assert_not_called()
