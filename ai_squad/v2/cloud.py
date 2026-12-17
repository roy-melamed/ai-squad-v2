"""Jira Cloud issue snapshots and a single-attempt, preflighted comment transport.

The supervisor owns the authorization, durable intent, and independent readback.
The read credential is never given to the OAuth client or sent to the tenant.
"""
import base64
from contextlib import contextmanager
from copy import deepcopy
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import time
from urllib.parse import urlencode
from uuid import UUID


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _id(value):
    _check(isinstance(value, str) and re.fullmatch("[1-9][0-9]*", value), "invalid Jira ID")
    return value


def _credential(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        info = os.fstat(handle.fileno())
        _check(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
               and not info.st_mode & 0o077, "private Jira reader required")
        return json.load(handle)


def _get(host, path, auth=None):
    headers = {"Accept": "application/json", "Cache-Control": "no-store"}
    if auth:
        headers["Authorization"] = auth
    connection = HTTPSConnection(host, timeout=10)
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            raise ConnectionError(f"Jira GET returned HTTP {response.status}")
        return json.loads(response.read())
    finally:
        connection.close()


class _MCP:
    """A dedicated ephemeral tool session. Never starts a model turn."""

    def __init__(self, process, connection, root):
        self.process = process
        self.deadline = time.monotonic() + 30
        self.buffer = b""
        self.sequence = 0
        self.rpc("initialize", {"clientInfo": {"name": "squad_tracker", "version": "2.0"},
                                "capabilities": {"experimentalApi": True}})
        self.rpc("initialized", {}, notify=True)
        session = self.rpc("thread/start", {"ephemeral": True, "cwd": root, "sandbox": "read-only"})
        _check(session["thread"]["cwd"] == root, "incorrect tracker working directory")
        self.thread = session["thread"]["id"]
        self.connection = connection
        servers = self.rpc("mcpServerStatus/list", {"threadId": self.thread,
                           "serverName": connection, "detail": "toolsAndAuthOnly"})["data"]
        _check(len(servers) == 1 and servers[0]["name"] == connection, "wrong Jira connection")
        self.tools = servers[0]["tools"]

    def rpc(self, method, params, *, notify=False):
        self.sequence += 1
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            message["id"] = self.sequence
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        self.process.stdin.flush()
        if notify:
            return
        while True:
            if b"\n" not in self.buffer:
                remaining = self.deadline - time.monotonic()
                output = self.process.stdout
                if remaining <= 0 or not select.select([output], [], [], remaining)[0]:
                    raise TimeoutError("tracker client timeout")
                chunk = os.read(output.fileno(), 65536)
                if not chunk or len(self.buffer) > 8_000_000:
                    raise ConnectionError("invalid tracker client response")
                self.buffer += chunk
                continue
            line, self.buffer = self.buffer.split(b"\n", 1)
            reply = json.loads(line)
            if "method" in reply and "id" not in reply:
                continue
            _check("method" not in reply and reply.get("id") == self.sequence
                   and "error" not in reply, "unconfirmed tracker client request")
            return reply["result"]

    def invoke(self, tool, **arguments):
        _check(tool in self.tools, "Jira tool unavailable")
        reply = self.rpc("mcpServer/tool/call", {"threadId": self.thread, "server": self.connection,
                         "tool": tool, "arguments": arguments})
        _check(not reply.get("isError"), "Jira tool failed")
        if reply.get("structuredContent") is not None:
            return reply["structuredContent"]
        parts = [item["text"] for item in reply["content"] if item["type"] == "text"]
        _check(len(parts) == 1, "ambiguous Jira result")
        return json.loads(parts[0])


@contextmanager
def _writer(config):
    name, root = config["connection"], config["root"]
    setting = f'mcp_servers.{name}.url="https://mcp.atlassian.com/v1/mcp/authv2"'
    with subprocess.Popen([config["client"], "app-server", "-c", setting], cwd=root,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        try:
            yield _MCP(process, name, root)
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()


def _text(node):
    """Preserve paragraph boundaries for readback. Text alone never grants approval."""
    if isinstance(node, str):
        return node
    if node["type"] == "text":
        return node["text"]
    if node["type"] == "hardBreak":
        return "\n"
    if "content" not in node:
        return "\ufffc"
    separator = "\n" if node["type"] in {"doc", "bulletList", "orderedList", "listItem"} else ""
    return separator.join(_text(part) for part in node["content"])


class CloudJira:
    """One private binding per project. Unknown ownership or stage is not routable."""

    PERMISSIONS = ("BROWSE_PROJECTS", "ADD_COMMENTS", "EDIT_ISSUES", "ASSIGN_ISSUES",
                   "TRANSITION_ISSUES", "CREATE_ISSUES")

    def __init__(self, config):
        self.config = c = deepcopy(config)
        self.project = c["project"]
        self.project_id = _id(c["project_id"])
        _check(re.fullmatch("[A-Z][A-Z0-9]*", self.project)
               and re.fullmatch(r"[a-z0-9-]+\.atlassian\.net", c["site"])
               and re.fullmatch("[a-zA-Z0-9_-]+", c["connection"])
               and Path(c["client"]).is_absolute() and str(Path(c["root"]).resolve()) == c["root"]
               and c["human"] and c["agents"] and c["human"] != c["agents"]
               and (c["field"] is None or re.fullmatch("customfield_[0-9]+", c["field"]))
               and c["owners"] and all(c["owners"].values())
               and len(set(c["owners"].values())) == len(c["owners"])
               and c["active"] and not c["active"].keys() & c["excluded"].keys(),
               "invalid project or account binding")
        for ident in (*c["active"], *c["excluded"]):
            _id(ident)
        self._seen = {}

    def _request(self, path, **query):
        suffix = "?" + urlencode(query) if query else ""
        return _get("api.atlassian.com", f"/ex/jira/{self.cloud}/rest/{path}{suffix}", self.auth)

    def _api(self, path, **query):
        return self._request("api/3/" + path, **query)

    def _verify(self):
        c = self.config
        secret = _credential(c["credential"])
        self.cloud = str(UUID(secret["cloud"]))
        _check(_get(c["site"], "/_edge/tenant_info")["cloudId"] == self.cloud, "wrong Jira tenant")
        self.auth = "Basic " + base64.b64encode(
            (secret["email"] + ":" + secret["token"]).encode()).decode()
        who = self._api("myself")
        _check(who["active"] is True and who["accountId"] == c["agents"], "wrong Jira identity")
        self._project(self._api("project/" + self.project))
        perms = self._api("mypermissions", projectKey=self.project,
                          permissions=",".join(self.PERMISSIONS))["permissions"]
        actual = {key: perms[key]["havePermission"] is True for key in self.PERMISSIONS}
        _check(actual["BROWSE_PROJECTS"], "project browse permission missing")
        return actual

    def _project(self, project):
        _check(project["key"] == self.project and project["id"] == self.project_id,
               "incorrect Jira project")

    def _oauth(self, client):
        c = self.config
        user = client.invoke("atlassianUserInfo")
        _check(user["account_id"] == c["agents"] and user["account_status"] == "active",
               "wrong OAuth identity")
        resources = client.invoke("getAccessibleAtlassianResources")
        matches = [r for r in resources if r["url"].rstrip("/") == "https://" + c["site"]]
        _check({r["id"] for r in matches} == {self.cloud}
               and any("write:jira-work" in r["scopes"] for r in matches)
               and "addCommentToJiraIssue" in client.tools, "missing Jira OAuth scope")
        projects = client.invoke("getVisibleJiraProjects", cloudId=self.cloud, searchString=self.project,
                                 action="browse", maxResults=50)
        rows = [p for p in projects["values"] if p["key"] == self.project]
        _check(projects["isLast"] is True and len(rows) == 1, "ambiguous OAuth project")
        self._project(rows[0])

    def capabilities(self):
        permissions = self._verify()
        result = {"read": True, "comment": False, "permissions": permissions, "board": False}
        try:
            boards = self._request("agile/1.0/board", projectKeyOrId=self.project_id)
            matches = [b for b in boards["values"] if b["location"].get("projectKey") == self.project
                       and str(b["location"].get("projectId")) == self.project_id]
            if boards["isLast"] is True and len(matches) == 1:
                board = _id(str(matches[0]["id"]))
                layout = self._request(f"agile/1.0/board/{board}/configuration")
                _check(str(layout["id"]) == board, "unexpected board")
                result.update(board=True, board_id=board, columns=[
                    [col["name"], [str(s["id"]) for s in col["statuses"]]]
                    for col in layout["columnConfig"]["columns"]])
        except (OSError, KeyError, TypeError, ValueError):
            result["board"] = False
        if permissions["ADD_COMMENTS"]:
            try:
                with _writer(self.config) as client:
                    self._oauth(client)
                result["comment"] = True
            except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
                pass
        return result

    def _account(self, account):
        if account:
            for name in ("agents", "human"):
                if account.get("accountId") == self.config[name]:
                    return name
        return "other"

    def _owner(self, fields):
        c = self.config
        if c["field"]:
            ids = [(fields.get(c["field"]) or {}).get("id")]
        else:
            ids = fields["labels"]
            if c.get("owner_prefix") and any(
                    label.startswith(c["owner_prefix"]) and label not in c["owners"].values()
                    for label in ids):
                return "unknown"
        owners = [role for role, option in c["owners"].items() if option in ids]
        return owners[0] if len(owners) == 1 else "unknown"

    def _comment(self, raw):
        return {"id": raw["id"], "author": self._account(raw["author"]),
                "created": raw["created"], "updated": raw["updated"], "text": _text(raw["body"])}

    def _comments(self, issue_id):
        rows, seen, total = [], set(), None
        while True:
            page = self._api(f"issue/{issue_id}/comment", startAt=len(rows), maxResults=100,
                             orderBy="created")
            if total is None:
                total = page["total"]
            _check(type(total) is int and total >= 0 and page["total"] == total
                   and page["startAt"] == len(rows) and isinstance(page["comments"], list),
                   "inconsistent comment page")
            for raw in page["comments"]:
                ident = _id(raw["id"])
                _check(ident not in seen and raw["created"] and raw["updated"], "ambiguous comment")
                seen.add(ident)
                rows.append(self._comment(raw))
            if len(rows) == total:
                return rows
            _check(page["comments"] and len(rows) < total, "incomplete comment page")

    def _issues(self, statuses):
        fields = ["project", "status", "assignee", "updated", "issuelinks", "labels"]
        if self.config["field"]:
            fields.append(self.config["field"])
        query = f"project = {self.project} AND status IN ({','.join(sorted(statuses))}) ORDER BY key ASC"
        args = dict(jql=query, fields=",".join(fields), maxResults=100)
        tokens = set()
        while True:
            page = self._api("search/jql", **args)
            _check(isinstance(page["issues"], list) and not page.get("warningMessages"),
                   "incomplete issue search")
            yield from page["issues"]
            token = page.get("nextPageToken")
            if page.get("isLast") is True and not token:
                return
            _check(page.get("isLast") is not True and isinstance(token, str) and token
                   and token not in tokens and page["issues"], "invalid issue cursor")
            tokens.add(token)
            args["nextPageToken"] = token

    def snapshot(self):
        self._seen.clear()
        self._verify()
        catalog = {}
        for kind in self._api("project/" + self.project + "/statuses"):
            for stage in kind["statuses"]:
                ident = _id(stage["id"])
                _check(catalog.setdefault(ident, stage["name"]) == stage["name"], "conflicting status")
        statuses = {i for i, name in catalog.items() if self.config["excluded"].get(i) != name}
        _check(statuses, "empty Jira status catalog")
        rows, keys, seen = {}, set(), set()
        for row in self._issues(statuses):
            key, ident, fields = row["key"], _id(row["id"]), row["fields"]
            self._project(fields["project"])
            _check(re.fullmatch(self.project + "-[1-9][0-9]*", key) and key not in keys
                   and ident not in seen and isinstance(fields["updated"], str) and fields["updated"]
                   and isinstance(fields["labels"], list) and isinstance(fields["issuelinks"], list),
                   "ambiguous issue")
            seen.add(ident)
            keys.add(key)
            stage = fields["status"]
            sid = _id(stage["id"])
            if self.config["excluded"].get(sid) == stage["name"]:
                continue
            unknown = (catalog.get(sid) != stage["name"]
                       or self.config["active"].get(sid) != stage["name"])
            rows[key] = {"id": ident, "updated": fields["updated"], "status": stage["name"],
                         "status_id": sid, "owner": "unknown" if unknown else self._owner(fields),
                         "unknown": unknown,
                         "assignee": self._account(fields["assignee"]),
                         "labels": sorted(fields["labels"]),
                         "dependencies": sorted(link["inwardIssue"]["key"] for link in fields["issuelinks"]
                                                if link["type"]["name"] == "Blocks" and "inwardIssue" in link),
                         "comments": self._comments(ident)}
        self._seen = {k: (v["id"], v["updated"], v["status_id"]) for k, v in rows.items()
                      if not v["unknown"] and v["owner"] != "unknown"}
        return rows

    def comment(self, key, text):
        """Make one attempt. Only the caller's independent readback settles delivery."""
        _check(key in self._seen and isinstance(text, str) and text.strip() and len(text) <= 4000,
               "unverified issue or invalid comment")
        ident, updated, status = self._seen.pop(key)
        _check(self._verify()["ADD_COMMENTS"], "comment permission missing")
        with _writer(self.config) as client:
            self._oauth(client)
            current = self._api("issue/" + ident, fields="project,status,updated")
            fields = current["fields"]
            self._project(fields["project"])
            _check(current["id"] == ident and current["key"] == key and fields["updated"] == updated
                   and fields["status"]["id"] == status
                   and fields["status"]["name"] == self.config["active"][status], "issue changed")
            paragraphs = [{"type": "paragraph", "content": (
                [{"type": "text", "text": line}] if line else [])} for line in text.split("\n")]
            body = json.dumps({"type": "doc", "version": 1, "content": paragraphs})
            client.invoke("addCommentToJiraIssue", cloudId=self.cloud, issueIdOrKey=ident,
                          commentBody=body, contentFormat="adf")

    def confirm(self, key, expected):
        """Re-read an exact prerequisite only while its dependent is in scope."""
        _check(re.fullmatch(self.project + "-[1-9][0-9]*", key), "foreign prerequisite")
        row = self._api("issue/" + key, fields="project,status,updated")
        fields = row["fields"]
        self._project(fields["project"])
        status = fields["status"]
        return (row["key"] == key and status["id"] in self.config["excluded"]
                and self.config["excluded"][status["id"]] == status["name"]
                and expected == [row["id"], status["id"], fields["updated"]])


    def current(self, key):
        """Verify the selected issue one last time before worker delivery."""
        ident, updated, status = self._seen[key]
        current = self._api("issue/" + ident, fields="project,status,updated")
        fields = current["fields"]
        self._project(fields["project"])
        return (current["id"] == ident and current["key"] == key and fields["updated"] == updated
                and fields["status"]["id"] == status
                and fields["status"]["name"] == self.config["active"][status])
