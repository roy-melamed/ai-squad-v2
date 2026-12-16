"""A fixture-only Jira adapter and a durable, serialized local service.

Card projection consumes the core's verified state. Tracker events describe
observations, never PRD approval or authority to spend or deploy.
"""

from contextlib import closing
from hashlib import sha256
import json
import os
import sqlite3


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _text(value):
    return type(value) is str and bool(value.strip()) and value.isprintable() and value.strip() == value


def _native_id(binding, key):
    return "jira-" + sha256(_json([binding, key]).encode()).hexdigest()


def default_layout():
    columns = ["open", "active", "held", "investigation", "acceptance", "accepted"]
    return {
        "columns": columns,
        "categories": {name: "indeterminate" for name in columns} | {
            "open": "new", "accepted": "done",
        },
        "transitions": {name: [other for other in columns if other != name] for name in columns},
    }


def _validate(layout):
    columns, categories, transitions = (layout.get(k) for k in ("columns", "categories", "transitions"))
    if (not isinstance(columns, list) or not columns or not all(map(_text, columns))
            or len(set(columns)) != len(columns)
            or not isinstance(categories, dict) or not isinstance(transitions, dict)
            or set(columns) != set(categories) or set(columns) != set(transitions)
            or any(value not in ("new", "indeterminate", "done") for value in categories.values())
            or any(not isinstance(row, list) or any(to not in columns for to in row)
                   or len(set(row)) != len(row) for row in transitions.values())):
        raise ValueError("invalid Jira layout, categories or transitions")


def _valid_card(state, reservation, card):
    outcome, status = card.get("outcome"), card.get("status")
    board = state["board"]
    if (not board or reservation.get("outcome") != outcome
            or not all(_text(card.get(key)) for key in ("outcome", "owner", "status", "next_action"))
            or "last_result" not in card or (card["last_result"] is not None and not _text(card["last_result"]))
            or type(card.get("next_check")) not in (int, float) or card["next_check"] < 0
            or card.get("revision", reservation["revision"]) != reservation["revision"]
            or reservation["revision"] in state["retired"].get(outcome, [])):
        return False
    previous = state["cards"].get(outcome)
    transitions = board["layout"]["transitions"]
    if status not in transitions or (previous and previous["status"] != status
                                     and status not in transitions.get(previous["status"], [])):
        return False
    if status == "accepted" and not any(
            event.get("decision") == "accept" and event["outcome"] == outcome
            and event["revision"] == reservation["revision"] and event["verified"] is True
            for event in state["events"]):
        return False
    question = card.get("question")
    if status == "acceptance" and (
            not isinstance(question, dict) or not _text(card["last_result"])
            or question.get("id") != f'{outcome}:accept:{reservation["revision"]}'):
        return False
    return question is None or (
        card["owner"] == state["binding"]["human"] and isinstance(question, dict)
        and all(_text(question.get(key)) for key in ("id", "recommendation", "tradeoff", "waiting"))
    )


def _apply(state, reservation, intent, permissions):
    key, kind = reservation.get("id"), intent.get("kind")
    binding = state["binding"]
    if (kind not in permissions or reservation.get("project") != binding["project"]
            or reservation.get("action", kind) != kind
            or not _text(key) or not _text(reservation.get("revision"))):
        return False
    record = {"reservation": reservation, "intent": intent, "native_id": _native_id(binding, key)}
    if key in state["operations"]:
        return _json(record) == _json(state["operations"][key])
    if kind == "board":
        if (intent.get("automation_identity") != binding["automation"]
                or not isinstance(intent.get("layout"), dict)):
            return False
        _validate(intent["layout"])
        if any(card["status"] not in intent["layout"]["columns"] for card in state["cards"].values()):
            return False
        previous = state["board"]
        state["board"] = intent
    elif kind == "card" and _valid_card(state, reservation, intent):
        outcome = intent["outcome"]
        previous = state["cards"].get(outcome)
        state["cards"][outcome] = intent
        old = state["revisions"].get(outcome)
        if old and old != reservation["revision"]:
            state["retired"].setdefault(outcome, []).append(old)
        state["revisions"][outcome] = reservation["revision"]
    else:
        return False
    state["operations"][key] = record
    if _json(previous) != _json(intent):
        state["writes"][kind] += 1
    return True


def _decision(state, event, card):
    outcome, revision = event["outcome"], event["revision"]
    if (event["edited"] is not False or event["author"] != state["binding"]["human"]
            or (event["decision"] not in ("pause", "resume") and card["owner"] != event["author"])
            or revision != state["revisions"][outcome]
            or card.get("revision", revision) != revision
            or card["status"] not in state["board"]["layout"]["columns"]):
        return False
    action, question = event["decision"], event["question"]
    current = (card.get("question") or {}).get("id")
    if action in ("pause", "resume"):
        control = f"{outcome}:pause:{revision}"
        if card["status"] == "accepted" or question != (current or control):
            return False
        paused = state["paused"].get(outcome, False)
        if paused != (action == "resume"):
            return False
        state["paused"][outcome] = not paused
        return True
    if not current or question != current or state["paused"].get(outcome, False):
        return False
    acceptance = current == f"{outcome}:accept:{revision}"
    if acceptance and card["status"] != "acceptance":
        return False
    allowed = ("accept", "reject") if acceptance else ("proceed",)
    answered = [outcome, revision, current]
    if action not in allowed or answered in state["answered"]:
        return False
    state["answered"].append(answered)
    if action == "reject":
        state["paused"][outcome] = True
    return True


def _event(state, data):
    outcome = data["outcome"]
    card = state["cards"].get(outcome)
    if not card:
        raise ValueError("unknown Jira outcome")
    events = state["events"]
    key = data.pop("event_id") or f"change-{len(events) + 1}"
    if not _text(key):
        raise ValueError("invalid event ID")
    previous = next((event for event in events if event["id"] == key), None)
    if previous:
        if any(previous.get(name) != value for name, value in data.items()):
            raise ValueError("conflicting Jira event")
        return previous
    revision = state["revisions"][outcome]
    event = {"id": key, "project": state["binding"]["project"], "revision": revision, **data}
    if data["kind"] == "decision":
        event["verified"] = _decision(state, event, card)
    elif data["kind"] == "revision":
        if (not _text(data["revision"]) or data["revision"] == revision
                or data["revision"] in state["retired"].get(outcome, [])
                or data["previous_revision"] != revision):
            raise ValueError("stale Jira revision change")
        state["retired"].setdefault(outcome, []).append(revision)
        state["revisions"][outcome] = data["revision"]
        event["verified"] = True
    elif data["kind"] == "status" and _text(data["status"]):
        if card["status"] == data["status"]:
            return None
        card["status"] = data["status"]
        event["verified"] = True
    else:
        raise ValueError("invalid Jira event")
    events.append(event)
    return event


class LocalJiraService:
    """Process a JSON request in one SQLite transaction, without a network."""

    def __init__(self, path, binding, permissions):
        self.path = os.path.abspath(path)
        self.permissions = sorted(set(permissions) & {"board", "card"})
        os.close(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS jira (id INTEGER PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO jira VALUES (1, ?)", (_json({
                "binding": binding, "board": None, "cards": {}, "revisions": {}, "events": [],
                "writes": {"board": 0, "card": 0}, "operations": {}, "answered": [], "paused": {},
                "retired": {},
            }),))
            if self._load(db)["binding"] != binding:
                raise ValueError("Jira service belongs to another project or identity")

    @staticmethod
    def _load(db):
        return json.loads(db.execute("SELECT data FROM jira WHERE id=1").fetchone()[0])

    def request(self, payload):
        request = json.loads(payload)
        method = request["method"]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            state = self._load(db)
            if state["binding"] != request["binding"]:
                raise ValueError("crossed Jira binding")
            result = self._handle(state, method, request["params"])
            if method in ("apply", "event") and result:
                db.execute("UPDATE jira SET data=? WHERE id=1", (_json(state),))
        return _json({"binding": state["binding"], "result": result})

    def _handle(self, state, method, params):
        if method == "snapshot":
            return {key: state[key] for key in ("board", "cards", "writes")} | {
                "permissions": self.permissions,
            }
        if method == "event":
            return _event(state, params)
        if method == "read":
            cursor = params["cursor"]
            events = state["events"]
            if cursor is not None and (not _text(cursor) or not cursor.isdecimal()):
                raise ValueError("invalid Jira cursor")
            offset = 0 if cursor is None else int(cursor)
            if offset < 0 or offset > len(events):
                raise ValueError("invalid Jira cursor")
            return {"events": events[offset:], "cursor": str(len(events)), "complete": True}
        if method == "apply":
            return _apply(state, params["reservation"], params["intent"], self.permissions)
        if method == "readback":
            record = state["operations"].get(params["id"])
            if record is None:
                return None
            intent = record["intent"]
            if (intent["kind"] == "card"
                    and state["revisions"][intent["outcome"]] != record["reservation"]["revision"]):
                return None
            observed = state["board"] if intent["kind"] == "board" else state["cards"][intent["outcome"]]
            return {**record, "observed": observed, "permissions": self.permissions}
        raise ValueError("unknown Jira request")


class JiraTracker:
    """The service may be replaced with another local JSON request handler."""

    def __init__(self, path, project, human="owner", automation="automation", *,
                 layout=None, permissions=("board", "card"), identity=None, service=None):
        if not all(map(_text, (project, human, automation))) or human == automation:
            raise ValueError("distinct Jira identities and a project are required")
        self.binding = {"project": project, "human": human, "automation": automation, "identity": identity}
        self.layout = default_layout() if layout is None else layout
        _validate(self.layout)
        self.service = service if service is not None else LocalJiraService(path, self.binding, permissions)

    def _call(self, method, **params):
        request = {"binding": self.binding, "method": method, "params": params}
        response = json.loads(self.service.request(_json(request)))
        if response["binding"] != self.binding:
            raise ValueError("foreign Jira response")
        return response["result"]

    def snapshot(self):
        return self._call("snapshot")

    def capabilities(self):
        return self.snapshot()["permissions"]

    def setup(self):
        intent = {"kind": "board", "outcome": "", "layout": self.layout,
                  "automation_identity": self.binding["automation"]}
        revision = sha256(_json(intent).encode()).hexdigest()
        reservation = {"project": self.binding["project"], "id": "setup-" + revision,
                       "revision": revision, "packet": intent}
        return self.apply(reservation, intent)

    def apply(self, reservation, intent):
        """A success response alone never confirms the write."""
        if (reservation.get("project") != self.binding["project"]
                or _json(reservation.get("packet", intent)) != _json(intent)):
            return None
        try:
            if self._call("apply", reservation=reservation, intent=intent) is True:
                return self.readback(reservation)
        except (TimeoutError, ConnectionError):
            return None

    def readback(self, reservation):
        if reservation.get("project") != self.binding["project"]:
            return None
        try:
            result = self._call("readback", id=reservation["id"])
        except (TimeoutError, ConnectionError):
            return None
        if not result or _json(result["reservation"]) != _json(reservation):
            return None
        actual = result["observed"]
        if (_json(result["intent"]) != _json(actual)
                or _json(reservation.get("packet", actual)) != _json(actual)
                or actual["kind"] not in result["permissions"]):
            return None
        native = result.get("native_id")
        if native != _native_id(self.binding, reservation["id"]):
            return None
        return {**reservation, "observed": actual, "status": "pass",
                "native_id": native, "evidence": "fixture://jira/" + native}

    def read(self, cursor=None):
        try:
            page = self._call("read", cursor=cursor)
            if (page.get("complete") is True and isinstance(page.get("events"), list)
                    and _text(page.get("cursor"))):
                return page
        except (TimeoutError, ConnectionError, ValueError):
            pass
        return {"events": [], "cursor": cursor, "complete": False}

    def reply(self, outcome, decision, *, author, revision, question, event_id=None, edited=False):
        return self._call("event", kind="decision", outcome=outcome, decision=decision,
                          author=author, revision=revision, question=question,
                          event_id=event_id, edited=edited)

    def status(self, outcome, status, *, event_id=None):
        return self._call("event", kind="status", outcome=outcome, status=status, event_id=event_id)

    def revision(self, outcome, revision, previous_revision, *, event_id=None):
        return self._call("event", kind="revision", outcome=outcome, revision=revision,
                          previous_revision=previous_revision, event_id=event_id)
