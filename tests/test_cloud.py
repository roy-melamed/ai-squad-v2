"""Jira contract tests. All network and tool calls are replaced at the boundary."""
from contextlib import nullcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

from ai_squad.v2 import cloud


CLOUD = "cb9a92f9-c26a-44ff-8b05-cad10710fa23"
PROJECT = {"key": "ABC", "id": "7"}
ACTIVE = {"id": "20", "name": "Working"}
CLOSED = {"id": "21", "name": "Archived"}


def issue(number, stage=ACTIVE):
    return {"id": str(100 + number), "key": "ABC-" + str(number), "fields": {
        "project": PROJECT, "status": stage, "labels": ["owner-engineer"],
        "assignee": {"accountId": "robot"}, "updated": "2026-03-04T01:02:03Z",
        "issuelinks": [{"type": {"name": "Blocks"}, "inwardIssue": {"key": "ABC-4"}}],
    }}


class CloudTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.secret = root / "reader"
        self.secret.write_text(json.dumps({"email": "reader", "token": "dummy", "cloud": CLOUD}))
        self.secret.chmod(0o600)
        self.config = {"project": "ABC", "project_id": "7", "site": "test.atlassian.net",
                       "agents": "robot", "human": "owner", "root": str(root),
                       "field": None, "owners": {"engineer": "owner-engineer", "human": "owner-human"},
                       "active": {"20": "Working"}, "excluded": {"21": "Archived"},
                       "credential": str(self.secret), "client": "/unavailable", "connection": "example"}
        self.api = cloud.CloudJira(self.config)
        self.tenant = CLOUD
        self.reader = self.writer = "robot"
        self.scopes = ["write:jira-work"]
        self.tools = ["addCommentToJiraIssue"]
        self.browse = self.comment = True
        self.project = PROJECT
        self.status = [ACTIVE, CLOSED, {"id": "22", "name": "New"}]
        self.rows = [issue(1)]
        self.pages = [{"isLast": True, "issues": self.rows}]
        self.posts = []
        self.history = []
        self.calls = []
        patcher = patch.object(cloud, "_get", self.get)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(cloud, "_writer", lambda config: nullcontext(self))
        patcher.start()
        self.addCleanup(patcher.stop)

    def invoke(self, tool, **args):
        if tool == "atlassianUserInfo":
            return {"account_id": self.writer, "account_status": "active"}
        if tool == "getAccessibleAtlassianResources":
            return [{"url": "https://test.atlassian.net/", "id": CLOUD, "scopes": self.scopes}]
        if tool == "getVisibleJiraProjects":
            self.assertEqual(args["cloudId"], CLOUD)
            return {"isLast": True, "values": [self.project]}
        self.assertEqual(tool, "addCommentToJiraIssue")
        self.posts.append(args)
        raise TimeoutError("lost response")

    def get(self, host, path, auth=None):
        self.calls.append(path)
        if host == self.config["site"]:
            self.assertIsNone(auth)
            self.assertEqual(path, "/_edge/tenant_info")
            return {"cloudId": self.tenant}
        self.assertEqual(host, "api.atlassian.com")
        self.assertTrue(auth.startswith("Basic "))
        prefix = f"/ex/jira/{CLOUD}/rest/"
        self.assertTrue(path.startswith(prefix))
        route, _, query = path[len(prefix):].partition("?")
        args = parse_qs(query)
        if route.startswith("agile/"):
            raise ConnectionError("no board scope")
        if route == "api/3/myself":
            return {"active": True, "accountId": self.reader}
        if route == "api/3/project/ABC":
            return self.project
        if route == "api/3/mypermissions":
            self.assertEqual(args["projectKey"], ["ABC"])
            permissions = {p: {"havePermission": True} for p in self.api.PERMISSIONS}
            permissions["BROWSE_PROJECTS"]["havePermission"] = self.browse
            permissions["ADD_COMMENTS"]["havePermission"] = self.comment
            return {"permissions": permissions}
        if route == "api/3/project/ABC/statuses":
            return [{"statuses": self.status}]
        if route == "api/3/search/jql":
            self.assertEqual(args["jql"], ["project = ABC AND status IN (20,22) ORDER BY key ASC"])
            if len(self.pages) == 1:
                return self.pages[0]
            return self.pages.pop(0)
        if route == "api/3/issue/101":
            return self.rows[0]
        if route.endswith("/comment"):
            offset = int(args["startAt"][0])
            return {"total": len(self.history), "startAt": offset,
                    "comments": self.history[offset:offset+1]}
        self.fail("unexpected call")

    def test_pagination_roles_dependencies_exclusions_unknowns(self):
        self.history = [{"id": str(i), "author": {"accountId": account}, "created": "a", "updated": "b",
                         "body": {"type": "doc", "content": [{"type": "paragraph", "content": [
                             {"type": "text", "text": "a"}, {"type": "hardBreak"},
                             {"type": "text", "text": "b"}]}]}}
                        for i, account in enumerate(["owner", "robot", "visitor"], start=1)]
        unknown = issue(2, self.status[2])
        unknown["fields"]["labels"].append("owner-human")
        self.pages = [{"issues": self.rows, "isLast": False, "nextPageToken": "more"},
                      {"issues": [unknown, issue(3, CLOSED)], "isLast": True}]
        rows = self.api.snapshot()
        self.assertEqual(sorted(rows), ["ABC-1", "ABC-2"])
        self.assertTrue(any("nextPageToken=more" in p for p in self.calls))
        self.assertTrue(rows["ABC-2"]["unknown"])
        self.assertEqual(rows["ABC-2"]["owner"], "unknown")
        self.assertEqual(rows["ABC-1"]["owner"], "engineer")
        self.assertEqual(rows["ABC-1"]["assignee"], "agents")
        self.assertEqual(rows["ABC-1"]["dependencies"], ["ABC-4"])
        self.assertEqual([c["author"] for c in rows["ABC-1"]["comments"]], ["human", "agents", "other"])
        self.assertEqual(rows["ABC-1"]["comments"][0]["text"], "a\nb")
        with self.assertRaises(ValueError):
            self.api.comment("ABC-2", "unverified")
        self.assertEqual(self.posts, [])

    def test_option_id_wins_over_display_text_and_labels(self):
        self.rows[0]["fields"]["customfield_17"] = {"id": "2", "value": "Misleading name"}
        self.rows[0]["fields"]["assignee"] = {"accountId": "owner"}
        cfg = dict(self.config, field="customfield_17", owners={"engineer": "1", "human": "2"})
        row = cloud.CloudJira(cfg).snapshot()["ABC-1"]
        self.assertEqual((row["assignee"], row["owner"]), ("human", "human"))

    def test_mixed_labels_and_changed_status_catalog_are_held(self):
        api = cloud.CloudJira(dict(self.config, owner_prefix="owner-"))
        self.rows[0]["fields"]["labels"].append("owner-unrecognized")
        self.assertEqual(api.snapshot()["ABC-1"]["owner"], "unknown")
        self.rows[0]["fields"]["labels"].pop()
        self.status[0] = dict(ACTIVE, name="Renamed")
        row = api.snapshot()["ABC-1"]
        self.assertTrue(row["unknown"])
        self.assertEqual(row["owner"], "unknown")
        with self.assertRaises(ValueError):
            api.comment("ABC-1", "ignored")
        self.assertFalse(self.posts)

    def test_incomplete_or_repeated_comments_are_rejected(self):
        with patch.object(self.api, "_api", return_value={"total": 1, "startAt": 0, "comments": []}):
            with self.assertRaises(ValueError):
                self.api._comments("101")
        self.history = [{"id": "3", "author": {"accountId": "owner"}, "created": "a",
                         "updated": "b", "body": "reply"}] * 2
        with self.assertRaises(ValueError):
            self.api.snapshot()
        with self.assertRaises(ValueError):
            self.api.comment("ABC-1", "ignored")

    def test_identity_tenant_project_and_secret_fail_closed(self):
        for field, bad in [("tenant", "foreign"), ("reader", "owner"), ("browse", False),
                           ("project", {"key": "ABC", "id": "9"})]:
            original = getattr(self, field)
            setattr(self, field, bad)
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.api.snapshot()
            setattr(self, field, original)
        self.secret.chmod(0o644)
        with self.assertRaises(ValueError):
            self.api.snapshot()
        self.assertFalse(any("search/jql" in p for p in self.calls))

    def test_malformed_or_partial_results_never_authorize(self):
        foreign = issue(1)
        foreign["fields"]["project"] = {"id": "8", "key": "ABC"}
        for pages in [[{"issues": self.rows, "isLast": False}],
                      [{"issues": [foreign], "isLast": True}],
                      [{"issues": [issue(1), issue(1)], "isLast": True}],
                      [{"issues": self.rows, "nextPageToken": "again"},
                       {"issues": [issue(2)], "nextPageToken": "again"}]]:
            self.pages = pages
            with self.assertRaises(ValueError):
                self.api.snapshot()
            with self.assertRaises(ValueError):
                self.api.comment("ABC-1", "ignored")
        self.assertFalse(self.posts)

    def test_permissions_and_oauth_are_independent(self):
        caps = self.api.capabilities()
        self.assertTrue(caps["read"] and caps["comment"])
        self.assertFalse(caps["board"])
        for field, bad in [("writer", "owner"), ("comment", False), ("tools", []), ("scopes", [])]:
            original = getattr(self, field)
            setattr(self, field, bad)
            caps = self.api.capabilities()
            self.assertTrue(caps["read"])
            self.assertFalse(caps["comment"])
            self.api.snapshot()
            with self.assertRaises(ValueError):
                self.api.comment("ABC-1", "not sent")
            setattr(self, field, original)
        self.assertFalse(self.posts)

    def test_comment_targets_verified_id_once_and_refuses_stale_issue(self):
        self.api.snapshot()
        self.rows[0]["fields"]["updated"] = "later"
        with self.assertRaises(ValueError):
            self.api.comment("ABC-1", "stale")
        self.api.snapshot()
        with self.assertRaises(TimeoutError):
            self.api.comment("ABC-1", "One\n\nTwo")
        with self.assertRaises(ValueError):
            self.api.comment("ABC-1", "One\n\nTwo")
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0]["issueIdOrKey"], "101")
        self.assertEqual(cloud._text(json.loads(self.posts[0]["commentBody"])), "One\n\nTwo")
