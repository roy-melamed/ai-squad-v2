"""Jira Cloud: find labelled tickets, read them, keep one comment for each round up to date.

The service changes labels and its own comment. It never moves a ticket to
another status, so it can't pull anything out of someone's review.
"""

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

from . import http
from .config import Jira as Settings, secret
from .errors import Rejected, Unavailable


@dataclass(frozen=True)
class Ticket:
    key: str
    title: str
    body: str           # description plus comments, from allowed people only
    problem: str = ""   # why this ticket may not start
    level: str = "standard"   # from the labels squad-light and squad-heavy


class Jira:
    def __init__(self, settings: Settings):
        self.s = settings
        self._me = None
        self.ready = f"{settings.label}-ready"

    def _call(self, method: str, path: str, body=None):
        pair = f"{self.s.email}:{secret(self.s.token_file)}".encode()
        try:
            return http.call(method, self.s.url.rstrip("/") + "/rest/api/3/" + path,
                             {"Authorization": "Basic " + base64.b64encode(pair).decode()}, body)
        except Unavailable as error:
            if method != "GET" and error.status in (401, 403):
                raise Unavailable(f"{error}. The Jira key probably can't write: a key with scopes needs write:jira-work, "
                                  "and its account needs the right to edit and comment", error.status) from None
            raise

    def sign_in(self) -> str:
        """Prove that our key works. Jira's search can't: with a dead key it just finds nothing."""
        self._me = self._call("GET", "myself")["accountId"]
        return self._me

    def can_write(self, project: str) -> str:
        """Prove that we may edit and comment in a project, without changing anything.

        Raises if we may not, and returns what stays uncertain. Jira doesn't show a key's scopes, so
        this sends two empty writes to a ticket that can't exist, number 0. A key without the scope
        is turned away with a 401 before Jira looks for the ticket. Otherwise the ticket isn't found.
        """
        wanted, doubts = ("BROWSE_PROJECTS", "EDIT_ISSUES", "ADD_COMMENTS", "EDIT_OWN_COMMENTS"), []
        try:
            answer = self._call("GET", "mypermissions?" + urlencode({"projectKey": project, "permissions": ",".join(wanted)}))
            missing = [name for name in wanted if not answer["permissions"].get(name, {}).get("havePermission")]
            if missing:
                raise Rejected(403, f"the squad's Jira account lacks {', '.join(missing)} in {project}")
        except Unavailable as error:
            if error.status not in (401, 403):
                raise
            doubts.append("Jira doesn't let this key see its account's permissions")
        for method, path in (("PUT", f"issue/{project}-0"), ("POST", f"issue/{project}-0/comment")):
            try:
                self._call(method, path, {})
                doubts.append(f"Jira accepted an empty {method} to a ticket that doesn't exist, so the key's scope is not proven")
            except Rejected as error:
                if error.status not in (400, 404):
                    raise
        return "; ".join(doubts)

    def labelled(self, projects) -> list[str]:
        """Keys of tickets that carry the ready label.

        Jira's search can lag behind by some seconds, so this is only a hint:
        read() looks at the ticket itself before anything starts.
        """
        names = ", ".join(f'"{key}"' for key in projects)
        query = {"jql": f'project in ({names}) AND labels = "{self.ready}" ORDER BY created ASC',
                 "fields": "labels", "maxResults": 50}
        keys, token = [], None
        while True:
            page = self._call("GET", "search/jql?" + urlencode(query | ({"nextPageToken": token} if token else {})))
            keys += [issue["key"] for issue in page["issues"]]
            before, token = token, page.get("nextPageToken")
            if not token or token == before or page.get("isLast"):
                return keys

    def read(self, key: str) -> Ticket | None:
        """The ticket as it is now, or None if it no longer has the ready label."""
        fields = self._call("GET", f"issue/{quote(key)}?fields=summary,description,labels,creator")["fields"]
        if self.ready not in fields["labels"]:
            return None
        comments = self._call("GET", f"issue/{quote(key)}/comment?maxResults=100&orderBy=-created")["comments"]
        # History last: an edit made while we were reading shows up in it.
        problem = self._problem(self._history(key), _who(fields.get("creator")))
        said = [plain(c["body"]) for c in reversed(comments)
                if _who(c.get("author")) in self.s.allowed
                and _who(c.get("updateAuthor") or c.get("author")) in self.s.allowed
                and not (_who(c.get("author")) == self._me and plain(c["body"]).startswith(self._marker(key)))]
        body = plain(fields.get("description")).strip()
        if said:
            body += "\n\nComments, oldest first:\n" + "\n".join(f"- {text.strip()}" for text in said)
        level = next((name for name in ("heavy", "light") if f"{self.s.label}-{name}" in fields["labels"]), "standard")
        return Ticket(key, fields["summary"], body, problem, level)

    def _history(self, key: str) -> list[dict]:
        changes, start = [], 0
        while True:
            page = self._call("GET", f"issue/{quote(key)}/changelog?maxResults=100&startAt={start}")
            changes += page["values"]
            start += len(page["values"])
            if page.get("isLast", True) or not page["values"]:
                return sorted(changes, key=lambda change: int(change["id"]))

    def _problem(self, history: list[dict], creator: str) -> str:
        """The label is the go-ahead, so check who gave it and what changed since."""
        by, since = creator, 0  # no history entry means the ticket was created with the label
        for number, change in enumerate(history, 1):
            for item in change["items"]:
                had, has = ((item.get(side) or "").split() for side in ("fromString", "toString"))
                if item["field"] == "labels" and self.ready in has and self.ready not in had:
                    by, since = _who(change.get("author")), number
        if by not in self.s.allowed:
            return "the label was added by someone who isn't on the allowed list"
        for change in history[since:]:
            if _who(change.get("author")) not in self.s.allowed and any(
                    item["field"] in ("summary", "description") for item in change["items"]):
                return "someone who isn't on the allowed list changed the ticket after it was labelled"
        return ""

    def show(self, key: str, state: str, remove_ready: bool) -> None:
        """Set the one squad label that says where the ticket stands."""
        names = ["working", "review", "blocked", "done"] + (["ready"] if remove_ready else [])
        change = [{"remove": f"{self.s.label}-{name}"} for name in names if name != state]
        if state:
            change.append({"add": f"{self.s.label}-{state}"})
        self._call("PUT", f"issue/{quote(key)}", {"update": {"labels": change}})

    def _marker(self, key: str) -> str:
        return f"AI squad report for {key}"

    def title(self, key: str, round: int) -> str:
        return f"{self._marker(key)}, round {round}"

    def put_comment(self, key: str, title: str, lines: list, known: str | None) -> str:
        """Make our one comment with this title say this. Returns its id, to pass in as known next time."""
        comment = known or self.find_comment(key, title)
        if comment and self.edit_comment(key, comment, title, lines):
            return comment
        return self.add_comment(key, title, lines)

    def find_comment(self, key: str, title: str) -> str | None:
        page = self._call("GET", f"issue/{quote(key)}/comment?maxResults=100&orderBy=-created")
        for comment in page["comments"]:
            if _who(comment.get("author")) == (self._me or self.sign_in()) \
                    and plain(comment["body"]).split("\n")[0] == title:
                return comment["id"]
        return None

    def add_comment(self, key: str, title: str, lines: list) -> str:
        return self._call("POST", f"issue/{quote(key)}/comment", {"body": document([title, *lines])})["id"]

    def edit_comment(self, key: str, comment: str, title: str, lines: list) -> bool:
        """False if somebody deleted the comment."""
        try:
            self._call("PUT", f"issue/{quote(key)}/comment/{comment}", {"body": document([title, *lines])})
            return True
        except Rejected as error:
            if error.status == 404:
                return False
            raise


def _who(person: dict | None) -> str:
    """Anonymous and deleted people have no id, and so are never on the allowed list."""
    return (person or {}).get("accountId") or ""


def plain(node) -> str:
    """Text of a Jira rich-text document (Atlassian Document Format)."""
    if not node:
        return ""
    if isinstance(node, str):
        return node
    kind = node.get("type")
    if kind == "text":
        links = [m["attrs"]["href"] for m in node.get("marks", ()) if m["type"] == "link"]
        text = node["text"]
        return f"{text} ({links[0]})" if links and links[0] != text else text
    if kind == "hardBreak":
        return "\n"
    if kind in ("mention", "emoji", "status", "inlineCard", "blockCard", "embedCard"):
        attrs = node.get("attrs", {})
        return attrs.get("text") or attrs.get("url") or attrs.get("shortName") or ""
    if kind == "date":
        return datetime.fromtimestamp(int(node["attrs"]["timestamp"]) / 1000, timezone.utc).strftime("%Y-%m-%d")
    inner = "".join(plain(child) for child in node.get("content", ()))
    if kind in ("listItem", "taskItem", "decisionItem"):
        return "- " + inner.strip() + "\n"
    if kind == "codeBlock":
        return f"```\n{inner}\n```\n"
    return inner + "\n" if kind in ("paragraph", "heading", "tableRow") else inner


def _clean(text: str) -> str:
    """Jira refuses control characters and very long comments."""
    return "".join(c for c in text[:4000] if c.isprintable() or c in "\n\t") or "-"


def document(lines: list) -> dict:
    """Paragraphs from a list of: "text", ("bold label", "text", optional link) or {"code": "text"}."""
    content = []
    for line in lines:
        if isinstance(line, dict):
            content.append({"type": "codeBlock", "content": [{"type": "text", "text": _clean(line["code"])}]})
            continue
        label, text, link = (("", line, None) if isinstance(line, str) else (*line, None)[:3])
        parts = [{"type": "text", "text": f"{label}: ", "marks": [{"type": "strong"}]}] if label else []
        part = {"type": "text", "text": _clean(text or "")}
        if link:
            part["marks"] = [{"type": "link", "attrs": {"href": link}}]
        content.append({"type": "paragraph", "content": [*parts, part]})
    return {"type": "doc", "version": 1, "content": content}
