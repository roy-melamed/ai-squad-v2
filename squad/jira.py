"""Jira Cloud: find tickets handed to the squad, read them, and write back.

What may start work, and where a ticket goes on the board, is decided in
board.py. This file only asks Jira and tells Jira.
"""

import base64
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

from . import http
from .config import Jira as Settings, secret
from .errors import Rejected, Unavailable


@dataclass(frozen=True)
class Hit:
    """One line of a search. Jira's search can lag behind by some seconds, so this is only a hint."""
    key: str
    status: str
    updated: str
    labelled: bool
    mine: bool          # assigned to the squad's own account
    over: bool          # Jira itself counts this status as finished


@dataclass(frozen=True)
class Ticket:
    key: str
    title: str
    body: str           # description plus comments, from allowed people only
    status: str
    parent: str         # the epic it belongs to, if any
    is_epic: bool
    labelled: bool      # handed over with the label, or else by assigning it
    by: str             # who handed it over
    at: str             # and when
    last: int           # the newest change in its history
    problem: str = ""   # why this ticket may not start
    trusted: bool = True            # handed over by someone on the list
    moved: tuple[int, str] = (0, "")  # the last change of status, and who made it
    said: int = 0       # the newest comment from someone on the list
    edited: int = 0     # their newest change to the title or description
    level: str = "standard"   # from the labels squad-light and squad-heavy
    ask: bool = False   # from the label squad-ask: a person wants to approve it, though it is no epic


@dataclass(frozen=True)
class Place:
    """Where a ticket is on the board, and where it can go."""
    status: str
    person: str
    over: bool
    moves: dict[str, str]  # status -> the transition that leads there


class Jira:
    def __init__(self, settings: Settings):
        self.s = settings
        self._me, self.name = None, "the squad"
        self.ready = f"{settings.label}-ready"

    def _call(self, method: str, path: str, body=None, file=None):
        try:
            return http.call(method, self._address(path), self._key()
                             | ({"X-Atlassian-Token": "no-check"} if file else {}), body, file=file)
        except Unavailable as error:
            if method != "GET" and error.status in (401, 403):
                raise Unavailable(f"{error}. The Jira key probably can't write: a key with scopes needs write:jira-work, "
                                  "and its account needs the right to edit and comment", error.status) from None
            raise

    def _address(self, path: str) -> str:
        return self.s.url.rstrip("/") + "/rest/api/3/" + path

    def _key(self) -> dict:
        pair = f"{self.s.email}:{secret(self.s.token_file)}".encode()
        return {"Authorization": "Basic " + base64.b64encode(pair).decode()}

    def sign_in(self) -> str:
        """Prove that our key works. Jira's search can't: with a dead key it just finds nothing."""
        me = self._call("GET", "myself")
        self._me, self.name = me["accountId"], me.get("displayName") or self.name
        return self._me

    @property
    def me(self) -> str:
        return self._me or self.sign_in()

    def can_write(self, project: str, pictures: bool = False) -> str:
        """Prove that we may edit, comment, move and assign in a project, without changing anything.

        Raises if we may not, and returns what stays uncertain. Jira doesn't show a key's scopes, so
        this sends empty writes to a ticket that can't exist, number 0. A key without the scope is
        turned away with a 401 before Jira looks for the ticket. Otherwise the ticket isn't found.
        """
        wanted, doubts = ("BROWSE_PROJECTS", "EDIT_ISSUES", "ADD_COMMENTS", "EDIT_OWN_COMMENTS",
                          "TRANSITION_ISSUES", "ASSIGN_ISSUES", "ASSIGNABLE_USER",
                          *(["CREATE_ATTACHMENTS"] if pictures else [])), []
        try:
            answer = self._call("GET", "mypermissions?" + urlencode({"projectKey": project, "permissions": ",".join(wanted)}))
            missing = [name for name in wanted if not answer["permissions"].get(name, {}).get("havePermission")]
            if missing:
                raise Rejected(403, f"the squad's Jira account lacks {', '.join(missing)} in {project}")
        except Unavailable as error:
            if error.status not in (401, 403):
                raise
            doubts.append("Jira doesn't let this key see its account's permissions")
        for method, path in (("PUT", ""), ("POST", "/comment"), ("POST", "/transitions"), ("PUT", "/assignee")):
            try:
                self._call(method, f"issue/{project}-0{path}", {})
                doubts.append(f"Jira accepted an empty {method} to a ticket that doesn't exist, so the key's scope is not proven")
            except Rejected as error:
                if error.status not in (400, 404):
                    raise
        return "; ".join(doubts)

    def statuses(self, project: str) -> dict[str, str]:
        """Every status a ticket of this project can have, with its category: new, indeterminate or done."""
        kinds = self._call("GET", f"project/{quote(project)}/statuses")
        return dict(sorted((status["name"], status["statusCategory"]["key"]) for kind in kinds for status in kind["statuses"]))

    def _search(self, jql: str) -> list[dict]:
        query = {"jql": jql, "fields": "labels,status,assignee,updated", "maxResults": 100}
        found, token = [], None
        while True:
            page = self._call("GET", "search/jql?" + urlencode(query | ({"nextPageToken": token} if token else {})))
            found += page["issues"]
            before, token = token, page.get("nextPageToken")
            if not token or token == before or page.get("isLast"):
                return found

    def _hit(self, issue: dict) -> Hit:
        fields = issue["fields"]
        return Hit(issue["key"], fields["status"]["name"], fields["updated"], self.ready in fields["labels"],
                   _who(fields.get("assignee")) == self.me, _over(fields["status"]))

    def handed(self, projects) -> list[Hit]:
        """Tickets that carry the ready label or are assigned to the squad."""
        names = ", ".join(f'"{key}"' for key in projects)
        jql = f'project in ({names}) AND (labels = "{self.ready}" OR assignee = "{self.me}") ORDER BY created ASC'
        return [self._hit(issue) for issue in self._search(jql)]

    def children(self, epic: str) -> list[Hit]:
        return [self._hit(issue) for issue in self._search(f'parent = "{epic}" ORDER BY created ASC')]

    def read(self, key: str, after: int = 0, given: tuple[str, str] | None = None,
             again: bool = False) -> Ticket | None:
        """The ticket as it is now, or None if nobody has handed it over since the change numbered after.

        The parts of an epic are handed over with the epic: given then says by whom and when.
        With again, the ticket is finished and still ours, so moving it back hands it over too.
        """
        fields = self._call("GET", f"issue/{quote(key)}?fields=summary,description,labels,creator,created,status,"
                                   "assignee,issuetype,parent")["fields"]
        labelled = self.ready in fields["labels"]
        if not labelled and not given and _who(fields.get("assignee")) != self.me:
            return None
        comments = self._call("GET", f"issue/{quote(key)}/comment?maxResults=100&orderBy=-created")["comments"]
        # History last: an edit made while we were reading shows up in it.
        history = self._history(key)
        creator = _who(fields.get("creator"))
        if given:
            by, at, number = *given, 0
            problem = self._changed_since(history, at) or (
                "someone who isn't on the allowed list added it to the epic later"
                if creator not in self.s.allowed and _time(fields["created"]) > _time(at) else "")
        else:
            by, at, number = self._handed_over(history, labelled, creator, fields["created"])
            back = next((c for c in reversed(history) if any(i["field"] == "status" for i in c["items"])), None)
            if again and not labelled and (number <= after or by == self.me) and back and int(back["id"]) > max(after, number) \
                    and _who(back.get("author")) in self.s.allowed:
                by, at, number = _who(back["author"]), back["created"], int(back["id"])
            if not labelled and (by == self.me or number <= after and (number or after)):
                return None  # the squad did that itself, or has already dealt with it
            problem = self._changed_since(history, at, number) if by in self.s.allowed else \
                f"the {'label was added' if labelled else 'ticket was assigned'} by someone who isn't on the allowed list"
        said = [c for c in comments if _who(c.get("author")) in self.s.allowed
                and _who(c.get("updateAuthor") or c.get("author")) in self.s.allowed
                and not (_who(c.get("author")) == self._me and plain(c["body"]).startswith(self._marker(key)))]
        body = plain(fields.get("description")).strip()
        if said:
            body += "\n\nComments, oldest first:\n" + "\n".join(f"- {plain(c['body']).strip()}" for c in reversed(said))
        level = next((name for name in ("heavy", "light") if f"{self.s.label}-{name}" in fields["labels"]), "standard")
        moved, edited = (0, ""), 0
        for change in history:
            for item in change["items"]:
                if item["field"] == "status":
                    moved = int(change["id"]), _who(change.get("author"))
                elif item["field"] in ("summary", "description") and _who(change.get("author")) in self.s.allowed:
                    edited = int(change["id"])
        return Ticket(key, fields["summary"], body, fields["status"]["name"], (fields.get("parent") or {}).get("key", ""),
                      fields["issuetype"].get("hierarchyLevel") == 1, labelled, by, at,
                      int(history[-1]["id"]) if history else 0, problem, by in self.s.allowed, moved,
                      max((int(c["id"]) for c in said), default=0), edited, level,
                      f"{self.s.label}-ask" in fields["labels"])

    def _history(self, key: str) -> list[dict]:
        changes, start = [], 0
        while True:
            page = self._call("GET", f"issue/{quote(key)}/changelog?maxResults=100&startAt={start}")
            changes += page["values"]
            start += len(page["values"])
            if page.get("isLast", True) or not page["values"]:
                return sorted(changes, key=lambda change: int(change["id"]))

    def _handed_over(self, history: list[dict], labelled: bool, creator: str, created: str) -> tuple[str, str, int]:
        """Who last added the label, or assigned the ticket to us, and when. The history knows."""
        by, at, number = creator, created, 0  # no entry means the ticket was created that way
        for change in history:
            for item in change["items"]:
                had, has = ((item.get(side) or "").split() for side in ("fromString", "toString"))
                if labelled and item["field"] == "labels" and self.ready in has and self.ready not in had \
                        or not labelled and item["field"] == "assignee" and item.get("to") == self._me:
                    by, at, number = _who(change.get("author")), change["created"], int(change["id"])
        return by, at, number

    def _changed_since(self, history: list[dict], at: str, number: int = 0) -> str:
        """The go-ahead was for the ticket as it was then."""
        for change in history:
            later = int(change["id"]) > number if number else _time(change["created"]) > _time(at)
            if later and _who(change.get("author")) not in self.s.allowed and any(
                    item["field"] in ("summary", "description") for item in change["items"]):
                return "someone who isn't on the allowed list changed the ticket after it was handed over"
        return ""

    def last_change(self, key: str, since: int) -> tuple[int, bool]:
        """The number of the newest change, and whether somebody else has reassigned the ticket since that one."""
        history = self._history(key)
        return int(history[-1]["id"]) if history else 0, any(
            int(change["id"]) > since and _who(change.get("author")) != self.me
            and any(item["field"] == "assignee" for item in change["items"]) for change in history)

    def last_move(self, key: str) -> tuple[int, str, int]:
        """The number of the last change of status, who made it, and the number of the newest change of any kind."""
        number, who, history = 0, "", self._history(key)
        for change in history:
            if any(item["field"] == "status" for item in change["items"]):
                number, who = int(change["id"]), _who(change.get("author"))
        return number, who, int(history[-1]["id"]) if history else 0

    def place(self, key: str) -> Place:
        issue = self._call("GET", f"issue/{quote(key)}?fields=status,assignee&expand=transitions")
        status = issue["fields"]["status"]
        return Place(status["name"], _who(issue["fields"].get("assignee")), _over(status),
                     {move["to"]["name"]: move["id"] for move in issue.get("transitions", ())
                      if move.get("isAvailable", True)})

    def move(self, key: str, transition: str) -> None:
        self._call("POST", f"issue/{quote(key)}/transitions", {"transition": {"id": transition}})

    def assign(self, key: str, person: str) -> None:
        self._call("PUT", f"issue/{quote(key)}/assignee", {"accountId": person})

    def show(self, key: str, state: str, remove_ready: bool) -> None:
        """Set the one squad label that says where the ticket stands. People never need to touch it."""
        names = ["working", "review", "blocked", "done"] + (["ready"] if remove_ready else [])
        change = [{"remove": f"{self.s.label}-{name}"} for name in names if name != state]
        if state:
            change.append({"add": f"{self.s.label}-{state}"})
        self._call("PUT", f"issue/{quote(key)}", {"update": {"labels": change}})

    def find_picture(self, key: str, name: str) -> dict | None:
        """The picture with this name, if it is on the ticket already."""
        for one in self._call("GET", f"issue/{quote(key)}?fields=attachment")["fields"].get("attachment") or ():
            if one["filename"] == name and _who(one.get("author")) == self.me:
                return self._picture(one)
        return None

    def add_picture(self, key: str, name: str, content: bytes) -> dict:
        return self._picture(self._call("POST", f"issue/{quote(key)}/attachments", file=(name, content))[0])

    def _picture(self, one: dict) -> dict:
        # A comment can show a picture only by its id in Atlassian's media store. Just the place that the attachment's
        # address points to names it. Without it, the comment has a link instead.
        place = re.search(r"/file/([0-9a-f-]{36})/", http.moved(self._address(f"attachment/content/{one['id']}"), self._key()))
        return {"link": f"{(self.s.site or self.s.url).rstrip('/')}/rest/api/3/attachment/content/{one['id']}",
                "media": place[1] if place else ""}

    def _marker(self, key: str) -> str:
        return f"AI squad report for {key}"

    def title(self, key: str, round: int) -> str:
        return f"{self._marker(key)}, round {round}"

    def put_comment(self, key: str, title: str, lines: list, known: str | None) -> str:
        """Make our one comment with this title say this. Returns its id, to pass in as known next time."""
        try:
            return self._put_comment(key, title, lines, known)
        except Rejected:
            if not any(isinstance(line, dict) and line.get("media") for line in lines):
                raise
        links = [line | {"media": ""} if isinstance(line, dict) and "media" in line else line for line in lines]
        return self._put_comment(key, title, links, known)  # Jira wouldn't show the pictures

    def _put_comment(self, key: str, title: str, lines: list, known: str | None) -> str:
        comment = known or self.find_comment(key, title)
        if comment and self.edit_comment(key, comment, title, lines):
            return comment
        return self.add_comment(key, title, lines)

    def find_comment(self, key: str, title: str) -> str | None:
        page = self._call("GET", f"issue/{quote(key)}/comment?maxResults=100&orderBy=-created")
        for comment in page["comments"]:
            if _who(comment.get("author")) == self.me \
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


def _over(status: dict) -> bool:
    return status.get("statusCategory", {}).get("key") == "done"


def _time(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%f%z")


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
    """Paragraphs from a list of: "text", ("bold label", "text", optional link), {"code": "text"} or a picture, as
    {"media": id, "caption": "text", "link": address}."""
    content = []
    for line in lines:
        if isinstance(line, dict) and "media" in line:
            if line["media"]:
                content += [{"type": "paragraph", "content": [{"type": "text", "text": _clean(line["caption"]) or "Picture",
                                                               "marks": [{"type": "strong"}]}]},
                            {"type": "mediaSingle", "attrs": {"layout": "center"}, "content": [
                                {"type": "media", "attrs": {"type": "file", "id": line["media"], "collection": ""}}]}]
                continue
            line = ("Picture", line["caption"], line["link"])
        if isinstance(line, dict):
            content.append({"type": "codeBlock", "content": [{"type": "text", "text": _clean(line["code"])}]})
            continue
        label, text, link = (("", line, None) if isinstance(line, str) else (*line, None)[:3])
        parts = [{"type": "text", "text": f"{label}: ", "marks": [{"type": "strong"}]}] if label else []
        for number, row in enumerate(_clean(text or "").split("\n")):
            parts += [{"type": "hardBreak"}] if number else []
            if row:  # Jira refuses an empty text
                parts.append({"type": "text", "text": row} | (
                    {"marks": [{"type": "link", "attrs": {"href": link}}]} if link else {}))
        content.append({"type": "paragraph", "content": parts})
    return {"type": "doc", "version": 1, "content": content}
