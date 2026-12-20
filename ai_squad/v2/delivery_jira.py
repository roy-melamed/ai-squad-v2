"""Opt-in Jira Cloud projection for the delivery engine.

Supply the private CloudJira configuration plus repository, generation, signing_key
(path to a private JSON string of 64 random hex digits), roles (worker names and
human accountId to owners keys), states (writable engine states to active status
IDs), optional active_by_phase (acknowledged work phase to active status ID),
transitions (source status ID to {target status ID: transition ID}),
human_only (untouchable status IDs), holds (issue keys), and routes keyed by
issue key. Each route pins id, revision, criterion, expected, authorized (bool),
owner (initial role), status (initial ID), question (or null), and dependencies
(inward Blocks key to [issue ID, excluded status ID, updated]). Optional work_owner
is the engine owner alias for open work, defaulting to owner. Map acceptance to
the review stage. A verified accept reply never advances the native Jira status.

Split edits, transitions and signed comments have separate reservations in the
parent DeliveryLedger. With the exclusive writer lock, supply authorize(job)
and authorize_comment(job, evidence) to fence every follow-on operation. Call
recover_comment(job) only under that lock on a pending job. readback is passive.
Never retry uncertain sends. A native write_credential in the reader's format
instead submits the complete change in one request on a compatible screen.
Never replace all labels. No installation, administration or release.
"""
from copy import deepcopy
from datetime import datetime, timezone
import hmac
from http.client import HTTPSConnection
import json
from pathlib import Path
import re

from . import cloud
from .cloud import CloudJira, _check, _credential, _id
from .dispatch import digest


def _text(value):
    return isinstance(value, str) and value and value == value.strip() and value.isprintable()


def _body(text):
    return {"type": "doc", "version": 1, "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": line}]}
        for line in text.split("\n")
    ]}


class _UntrustedHistory(ValueError):
    pass


class _Reader(CloudJira):
    def _comment(self, raw):
        row = super()._comment(raw)
        # Quotes, links, strike-through and edited text must never become commands.
        row["plain"] = (raw["body"] == _body(row["text"]) and "visibility" not in raw
                        and raw["author"].get("active") is True
                        and self._account(raw["updateAuthor"]) == row["author"]
                        and raw["created"] == raw["updated"])
        return row


def _post(writer, issue, change):
    transition = "transition" in change
    url = f"/ex/jira/{writer.cloud}/rest/api/3/issue/{_id(issue)}"
    if transition:
        url += "/transitions"
    connection = HTTPSConnection("api.atlassian.com", timeout=10)
    try:
        connection.request("POST" if transition else "PUT", url,
                           body=json.dumps(change).encode(),
                           headers={"Content-Type": "application/json", "Authorization": writer.auth})
        if connection.getresponse().status not in (200, 204):
            raise ConnectionError("Jira write unconfirmed")
    finally:
        connection.close()


def _time(value):
    _check(type(value) in (int, float) and value >= 0, "invalid timestamp")
    return f"{datetime.fromtimestamp(value, timezone.utc).isoformat()} ({value})"


def _epoch(text):
    return json.loads(text.rsplit(" (", 1)[-1].removesuffix(")"))


def _lines(projection):
    """Human-readable and reversible. Authenticate the exact displayed content."""
    p = projection
    when = _time(p["next_check"])
    result = p["last_result"]
    _check(result is None or (_text(result) and result != "Pending"), "invalid result")
    lines = [f"State · {p['state']}", f"Responsible · {p['owner']}",
             f"Candidate · {p['candidate']}", f"Last verified · {result or 'Pending'}",
             f"Next action · {p['next_action']}", f"Next check · {when}"]
    if p["state"] == "investigation":
        lines.append(f"Deadline · {_time(p['deadline'])}")
    if q := p["question"]:
        lines.extend([f"Question · {q['id']}", f"Recommendation · {q['recommendation']}",
                      f"Trade-off · {q['tradeoff']}", f"Waiting · {q['waiting']}"])
        actions = ("accept", "reject") if p["state"] == "acceptance" else ("proceed",)
        lines.extend(f"Reply · {action} {q['id']} {p['candidate']}" for action in actions)
    _check(all(_text(line) for line in lines), "invalid projection text")
    return lines


def _decode(lines):
    values = [line.partition(" · ")[2] for line in lines]
    _check(len(values) in (6, 7, 11, 12) and all(map(_text, values)), "invalid projection")
    state, owner, candidate, result, action, when = values[:6]
    question = None
    if len(values) > 7:
        question = dict(zip(("id", "recommendation", "tradeoff", "waiting"), values[6:10]))
    projection = dict(state=state, owner=owner, candidate=candidate, next_action=action,
                      next_check=_epoch(when),
                      last_result=None if result == "Pending" else result, question=question)
    if state == "investigation" and len(values) == 7:
        projection["deadline"] = _epoch(values[6])
    _check(_lines(projection) == lines, "changed projection")
    return projection


_ACTIVE_PHASES = ("assess", "repair", "review", "test", "investigate")


class DeliveryJira:
    def __init__(self, config, *, authorize=None, ledger=None, authorize_comment=None, predecessors=None):
        self.epics = {}
        self.predecessors = predecessors or {}
        self.ledger = ledger
        self.authorize_comment = authorize_comment
        self.reader = _Reader(config)
        self.config = c = self.reader.config
        self.authorize = authorize
        self.writer = None
        if "write_credential" in c:
            _check(not Path(c["write_credential"]).samefile(c["credential"]), "separate writer required")
            self.writer = CloudJira(dict(c, credential=c["write_credential"]))
        secret = _credential(c["signing_key"])
        _check(isinstance(secret, str) and re.fullmatch("[0-9a-f]{64}", secret), "invalid signing key")
        self.secret = bytes.fromhex(secret)
        _check(_text(c["repository"]) and _text(c["generation"]) and c["human"] in c["roles"]
               and isinstance(c["human_only"], list) and isinstance(c["holds"], list)
               and set(c["states"].values()) <= c["active"].keys() - set(c["human_only"])
               and set(c["roles"].values()) <= c["owners"].keys()
               and [alias for alias, role in c["roles"].items()
                    if role == c["roles"][c["human"]]] == [c["human"]], "unsafe delivery mapping")
        for field, allowed in (("active_by_phase", _ACTIVE_PHASES), ("queued_by_phase", ("review", "test"))):
            if field not in c:
                continue
            phases = c[field]
            targets = c["active"].keys() - set(c["human_only"]) - c["excluded"].keys()
            _check(isinstance(phases, dict) and phases.keys() <= set(allowed)
                   and all(isinstance(target, str) and target in targets
                           and target != c["states"]["acceptance"] for target in phases.values()),
                   "unsafe active phase mapping")
        seen = set()
        for key, route in c["routes"].items():
            _check(re.fullmatch(c["project"] + "-[1-9][0-9]*", key)
                   and _id(route["id"]) not in seen and route["owner"] in c["owners"]
                   and route["status"] in c["active"]
                   and route.get("work_owner", route["owner"]) in c["roles"]
                   and route.get("work_owner", route["owner"]) != c["human"]
                   and all(_text(route[k]) for k in ("criterion", "expected", "revision"))
                   and type(route["authorized"]) is bool and isinstance(route["dependencies"], dict),
                   "invalid delivery route")
            seen.add(route["id"])

    def _signature(self, key, token, lines):
        c = self.config
        binding = [c[k] for k in ("site", "project_id", "repository", "generation", "agents",
                                  "human", "roles", "owners", "field", "states", "active")]
        if "active_by_phase" in c:
            binding.append({"active_by_phase": c["active_by_phase"]})
        if "queued_by_phase" in c:
            binding.append({"queued_by_phase": c["queued_by_phase"]})
        route = c["routes"][key]
        payload = digest([binding, key, route, token, lines])
        return hmac.digest(self.secret, payload.encode(), "sha256").hex()

    def _message(self, job):
        key, token = job["outcome"], digest(job)
        lines = _lines(job["packet"]["intent"]["projection"])
        signature = self._signature(key, token, lines)
        return "\n".join([*lines, f"Delivery · {token} {signature}"])

    def _history(self, key, comments):
        """Verify all machine comments before using the latest or its replies."""
        tokens = set()
        projection = marker = None
        replies = []
        predecessor = self.predecessors.get(key)
        archived = iter(predecessor["markers"] if predecessor else ())
        pending = next(archived, None)
        for comment in comments:
            lines = comment["text"].split("\n")
            if comment["author"] == "agents" and (lines[-1].startswith("Delivery · ")
                                                    or lines[0].startswith("State · ")):
                _check(lines[-1].startswith("Delivery · "), "missing delivery signature")
                token, signature = lines[-1].removeprefix("Delivery · ").split(" ")
                _check(comment["plain"] and token not in tokens, "untrusted delivery history")
                tokens.add(token)
                if pending is not None:
                    _check(comment["id"] == pending["id"] and digest(comment) == pending["evidence"]
                           and token == pending["token"] and _decode(lines[:-1]) == pending["projection"],
                           "changed predecessor history")
                    pending = next(archived, None)
                    continue
                _check(hmac.compare_digest(self._signature(key, token, lines[:-1]), signature),
                       "untrusted delivery history")
                # A new marker closes the prior reply window. Keep its verified replies
                # visible so the engine can revoke a changed or deleted decision.
                projection, marker = _decode(lines[:-1]), comment
                self._status(projection)
            elif (projection and projection["question"] and comment["author"] == "human"
                  and comment["plain"] and int(comment["id"]) > int(marker["id"])):
                question, revision = projection["question"]["id"], projection["candidate"]
                actions = ("accept", "reject") if projection["state"] == "acceptance" else ("proceed",)
                for decision in actions:
                    if comment["text"] == f"{decision} {question} {revision}":
                        replies.append(dict(id=comment["id"], author=self.config["human"],
                                            verified=True, question=question,
                                            revision=revision, decision=decision))
        _check(pending is None, "missing predecessor history")
        return projection, marker, replies

    def _source(self, key, fields, comments):
        c = self.config
        return digest([c["site"], c["project_id"], c["generation"], key, c["routes"][key],
                       fields, comments])

    def _issue(self, key):
        c, reader = self.config, self.reader
        route = c["routes"][key]
        path = "issue/" + route["id"]
        names = ["project", "status", "updated", "assignee", "labels", "issuelinks",
                 "summary", "description"]
        parent = next((epic for epic, plan in self.epics.items() if key in plan["children"]), None)
        if parent:
            names.append("parent")
        if c["field"]:
            names.append(c["field"])
        row = reader._api(path, fields=",".join(names))
        fields = row["fields"]
        reader._project(fields["project"])
        _check(row["id"] == route["id"] and row["key"] == key and _text(fields["updated"])
               and isinstance(fields["labels"], list), "changed Jira issue")
        comments = reader._comments(route["id"])
        try:
            projection, marker, replies = self._history(key, comments)
        except (ValueError, TypeError, KeyError) as error:
            raise _UntrustedHistory("unverifiable delivery comments") from error
        owner = reader._owner(fields)
        account = "human" if owner == c["roles"][c["human"]] else "agents"
        status = fields["status"]["id"]
        predecessor = self.predecessors.get(key)
        if projection is None and predecessor:
            _check(predecessor["issue"] == route["id"], "foreign predecessor issue")
            tail = predecessor["markers"][-1]["projection"]
            expected_owner = predecessor["jira"]["roles"][tail["owner"]]
            expected_state = self._status(tail, predecessor["jira"])
        else:
            expected_owner = c["roles"][projection["owner"]] if projection else route["owner"]
            expected_state = self._status(projection) if projection else route["status"]
        valid = (owner == expected_owner and status == expected_state
                 and status not in c["human_only"] and fields["status"]["name"] == c["active"][status]
                 and fields["status"].get("statusCategory", {}).get("key") in ("new", "indeterminate")
                 and (account != "human" or projection is not None or bool(route.get("question")))
                 and reader._account(fields["assignee"]) == account
                 and fields["assignee"].get("active") is True)
        links = sorted(link["inwardIssue"]["key"] for link in fields["issuelinks"]
                       if link["type"]["name"] == "Blocks" and "inwardIssue" in link)
        dependencies = route["dependencies"]
        ready = (links == sorted(dependencies) and all(
            dep not in c["holds"] and reader.confirm(dep, dependencies[dep]) for dep in links))
        # Comment pagination or dependency checks may straddle an external edit.
        latest = reader._api(path, fields="updated")
        _check(latest["id"] == row["id"] and latest["key"] == key
               and latest["fields"]["updated"] == fields["updated"], "issue changed during read")
        source = self._source(key, fields, comments)
        item = dict(id=key, revision=route["revision"], criterion=route["criterion"],
                    expected=route["expected"], owner=route.get("work_owner", route["owner"]),
                    authorized=route["authorized"], held=key in c["holds"] or not valid,
                    dependencies_ready=ready, source=source, projection=projection,
                    question=route.get("question"))
        fields["_guard"] = digest([fields.get("summary"), fields.get("description"),
                                   fields["issuelinks"], comments])
        if parent:
            plan = self.epics[parent]
            linked = (fields.get("parent") or {})
            member = linked.get("key") == parent and linked.get("id") == plan["id"]
            done = (status == plan["complete"] and fields["status"]["name"] == c["excluded"][plan["complete"]])
            migrated = plan.get("migrated", {}).get(key) == fields["_guard"]
            if done or (migrated and status == c["states"]["investigation"]
                        and fields["status"]["name"] == c["active"][status]):
                valid = (owner in (plan["agent_role"], expected_owner) and account == "agents"
                         and reader._account(fields["assignee"]) == "agents"
                         and fields["assignee"].get("active") is True
                         and (not done or fields["status"]["statusCategory"]["key"] == "done"))
            valid = valid and member and not any(r["decision"] in ("accept", "reject") for r in replies)
            item.update(held=key in c["holds"] or not valid, technical_complete=done,
                        epic_guard=digest([fields["_guard"], parent, plan["id"]]))
        item["replies"] = replies if valid else []
        return item, fields, marker, valid

    def read(self):
        self.reader._verify()
        c = self.config
        outcomes = []
        for key, route in sorted(c["routes"].items()):
            try:
                outcomes.append(self._issue(key)[0])
            except _UntrustedHistory:
                # A full history with conflicting provenance holds its own issue.
                outcomes.append(dict(id=key, revision=route["revision"], criterion=route["criterion"],
                                     expected=route["expected"], owner=route["owner"],
                                     source="unverified", authorized=False, held=True,
                                     dependencies_ready=False, projection=None, question=None, replies=[]))
            except (ValueError, KeyError, TypeError, OSError):
                return dict(project=c["project"], repository=c["repository"], complete=False,
                            watermark=None, outcomes=[])
        return dict(project=c["project"], repository=c["repository"], complete=True,
                    watermark=digest(outcomes), outcomes=outcomes)

    def _status(self, projection, config=None):
        config = self.config if config is None else config
        state = projection["state"]
        _check(state in ("active", "decision", "held", "open", "investigation", "acceptance", "accepted"),
               "unknown projection")
        # A coverage investigation is a separate read-only QA operation.
        if state in ("open", "active") and projection["next_action"] == "investigate":
            projection = dict(projection, next_action="test")
        if state == "open" and projection["next_action"] in config.get("queued_by_phase", {}):
            return config["queued_by_phase"][projection["next_action"]]
        if state == "active" and "active_by_phase" in config:
            phase = projection["next_action"]
            _check(phase in _ACTIVE_PHASES, "unknown active work phase")
            return config["active_by_phase"].get(phase, config["states"]["active"])
        # Even after a decision the native approval transition remains human-only.
        return config["states"]["acceptance" if state == "accepted" else state]

    def _validate(self, job):
        c, key, packet = self.config, job["outcome"], job["packet"]
        route, intent = c["routes"][key], packet["intent"]
        _check(job["action"] == packet["operation"] == "project" and job["worker"] == "tracker"
               and _text(job["id"]) and c["project"] == job["project"] == intent["project"]
               and packet["generation"] == c["generation"] and packet["repository"] == c["repository"]
               and job["criterion"] == route["criterion"] and intent["outcome"] == key
               and job["revision"] == packet["input_revision"] == intent["revision"] == route["revision"]
               and re.fullmatch("[a-f0-9]{64}", intent["source"]), "foreign Jira intent")
        projection = intent["projection"]
        self._status(projection)
        _check(_decode(_lines(projection)) == projection and projection["owner"] in c["roles"]
               and len(self._message(job)) <= 4000, "invalid projection")
        if projection["question"] or projection["state"] in ("accepted", "decision", "acceptance"):
            _check(projection["owner"] == c["human"], "unauthorized decision owner")
        if projection["state"] == "acceptance":
            _check(projection["question"] and projection["last_result"], "missing acceptance evidence")
        if projection["state"] == "decision":
            _check(projection["question"] and projection["question"] == route["question"]
                   and projection["candidate"] == route["revision"], "changed question")
        return intent

    def _change(self, key, fields, projection, body, permissions):
        c = self.config
        owner, status = self.reader._owner(fields), fields["status"]["id"]
        role, target = c["roles"][projection["owner"]], self._status(projection)
        change = {"update": {"comment": [{"add": {"body": body}}]}}
        changes, editable = {}, set()
        if role != owner:
            if c["field"]:
                changes[c["field"]] = {"id": _id(c["owners"][role])}
            else:
                editable.add("labels")
                change["update"]["labels"] = [{"remove": c["owners"][owner]}, {"add": c["owners"][role]}]
        account = c["human"] if projection["owner"] == c["human"] else c["agents"]
        if fields["assignee"]["accountId"] != account:
            _check(permissions["ASSIGN_ISSUES"], "assignment permission missing")
            user = self.reader._api("user", accountId=account)
            _check(user["accountId"] == account and user["active"] is True, "unverified assignee")
            changes["assignee"] = {"accountId": account}
        if changes:
            change["fields"] = changes
            editable.update(changes)
        if editable:
            _check(permissions["EDIT_ISSUES"], "editing unavailable")
        if status != target:
            _check(permissions["TRANSITION_ISSUES"], "transition unavailable")
            transition = _id(c["transitions"][status][target])
            path = "issue/" + c["routes"][key]["id"] + "/transitions"
            options = (self.writer or self.reader)._api(path, expand="transitions.fields")["transitions"]
            matches = [row for row in options if row["id"] == transition]
            _check(len(matches) == 1 and matches[0].get("isAvailable", True) is True,
                   "unavailable transition")
            to = matches[0]["to"]
            _check(to["id"] == target and to["name"] == c["active"][target]
                   and to["statusCategory"]["key"] in ("new", "indeterminate")
                   and not any(field.get("required") and name not in editable
                               for name, field in matches[0]["fields"].items()),
                   "wrong transition or required fields")
            if not editable <= matches[0]["fields"].keys():
                _check(not any(
                    field.get("required") for field in matches[0]["fields"].values()),
                    "incompatible transition screen")
                change["split"] = True
            # A status-only transition may succeed while silently dropping
            # update.comment. Keep supported field edits on the transition,
            # then confirm the native change before reserving a comment.
            operations = matches[0]["fields"].get("comment", {}).get("operations")
            if self.writer and not (isinstance(operations, list) and "add" in operations
                                    and all(_text(name) for name in operations)):
                change["separate_comment"] = True
            change["transition"] = {"id": transition}
        return change

    def _events(self, job, phase=None, value=None):
        """Append one immutable reservation or receipt under the exact parent intent."""
        ledger = self.ledger
        if ledger is None:
            _check(phase is None, "missing phase ledger")
            return {}
        with ledger._db(write=phase is not None) as db:
            if phase:
                db.execute("""CREATE TABLE IF NOT EXISTS jira_effects (
                    job TEXT NOT NULL, phase TEXT NOT NULL, record TEXT NOT NULL,
                    PRIMARY KEY (job, phase))""")
                _check(db.execute("SELECT body,terminal FROM jobs WHERE id=?", (job["id"],)).fetchone()
                       == (ledger._job_body(job), None), "no pending project reservation")
                record = dict(job=digest(job), binding=digest(self.config), value=value)
                record["signature"] = self._signature(job["outcome"], digest(job), [phase, digest(record)])
                inserted = db.execute("INSERT OR IGNORE INTO jira_effects VALUES (?,?,?)",
                                      (job["id"], phase, json.dumps(record, sort_keys=True)))
                _check(inserted.rowcount == 1, "duplicate Jira phase")
            elif not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jira_effects'").fetchone():
                return {}
            events = {}
            for name, raw in db.execute("SELECT phase,record FROM jira_effects WHERE job=?", (job["id"],)):
                record = json.loads(raw)
                signature = record.pop("signature")
                expected = self._signature(job["outcome"], digest(job), [name, digest(record)])
                _check(hmac.compare_digest(signature, expected) and record["job"] == digest(job)
                       and record["binding"] == digest(self.config), "altered or crossed Jira effect")
                events[name] = record["value"]
            return events

    def _guard(self, fields):
        c = self.config
        status = fields["status"]
        _check(status["id"] not in c["human_only"] and status["name"] == c["active"][status["id"]]
               and status["statusCategory"]["key"] in ("new", "indeterminate")
               and fields["assignee"]["active"] is True, "unverified intermediate status")
        return dict(status=status["id"], owner=c["owners"][self.reader._owner(fields)],
                    assignee=fields["assignee"]["accountId"], labels=sorted(fields["labels"]),
                    immutable=fields["_guard"])

    def _plan(self, job, change, fields):
        """Prefer a single transition screen. Pin exact expected intermediate fields."""
        before = self._guard(fields)
        final = deepcopy(before)
        edits = {}
        if "fields" in change:
            edits["fields"] = values = change["fields"]
            if self.config["field"] in values:
                final["owner"] = values[self.config["field"]]["id"]
            if "assignee" in values:
                final["assignee"] = values["assignee"]["accountId"]
        if "labels" in change["update"]:
            labels = change["update"]["labels"]
            edits["update"] = {"labels": labels}
            final["labels"].remove(labels[0]["remove"])
            final["owner"] = labels[1]["add"]
            final["labels"] = sorted(final["labels"] + [final["owner"]])
        steps = []
        if edits and ("transition" not in change or change.get("split")):
            if self.writer:
                tag = self._signature(job["outcome"], digest(job), ["edit"])
                edits["historyMetadata"] = {"type": "squad", "extraData": {"reservation": tag}}
            steps.append(dict(name="edit", args=edits, target=deepcopy(final)))
            edits = {}
        if "transition" in change:
            final["status"] = self._status(job["packet"]["intent"]["projection"])
            tag = self._signature(job["outcome"], digest(job), ["transition"])
            args = dict(edits, transition=change["transition"],
                        historyMetadata={"type": "squad", "extraData": {"reservation": tag}})
            steps.append(dict(name="transition", args=args, target=final))
        return dict(before=before, steps=steps)

    def _tool(self, client, step):
        if self.writer:
            return None
        tool = "transitionJiraIssue" if step["name"] == "transition" else "editJiraIssue"
        _check(isinstance(client.tools, dict) and tool in client.tools, "missing OAuth mutation tool")
        properties = client.tools[tool]["inputSchema"]["properties"]
        args = step["args"]
        _check(all(properties.get(name, {}).get("type") == "object" for name in args)
               and ("transition" not in args
                    or properties["transition"]["properties"]["id"]["type"] == "string"),
               "unsupported Jira field schema")
        return tool

    def _send_step(self, client, key, step):
        ident = self.config["routes"][key]["id"]
        if self.writer:
            _post(self.writer, ident, step["args"])
        else:
            client.invoke(self._tool(client, step), cloudId=self.reader.cloud,
                          issueIdOrKey=ident, **step["args"])

    def _permissions(self):
        permissions = (self.writer or self.reader)._verify()
        if self.writer:
            _check(self.reader.cloud == self.writer.cloud and self.reader.auth != self.writer.auth,
                   "unverified writer credential")
        _check(permissions["ADD_COMMENTS"], "comment permission missing")
        return permissions

    def _history_page(self, key, cursor):
        issue = self.config["routes"][key]["id"]
        page = self.reader._api(f"issue/{issue}/changelog", startAt=cursor, maxResults=3)
        _check(page["startAt"] == cursor and type(page["total"]) is int and page["total"] >= cursor
               and isinstance(page["values"], list), "bad Jira changelog cursor")
        return page

    def _native_change(self, event, previous, step):
        c = self.config
        _check(event["author"]["accountId"] == c["agents"] and event["author"]["active"] is True
               and _id(event["id"]) and _text(event["created"]), "unverified Jira edit author")
        if "historyMetadata" in step["args"]:
            _check(event.get("historyMetadata", {}).get("extraData") ==
                   step["args"]["historyMetadata"]["extraData"], "wrong transition reservation")
        expected = {}
        for field, name in (("status", "status"), ("assignee", "assignee"), (c["field"], "owner")):
            if field and previous[name] != step["target"][name]:
                expected[field] = (previous[name], step["target"][name])
        if previous["labels"] != step["target"]["labels"]:
            expected["labels"] = (previous["labels"], step["target"]["labels"])
        observed = {}
        for item in event["items"]:
            name = item["fieldId"]
            _check(name not in observed, "duplicate change field")
            if name == "labels":
                observed[name] = (sorted(item["fromString"].split()), sorted(item["toString"].split()))
            else:
                observed[name] = (item["from"], item["to"])
        _check(expected and observed == expected, "unverified Jira change set")

    def _verify_step(self, job, plan, index):
        key = job["outcome"]
        cursor = plan["cursor"]
        page = self._history_page(key, cursor)
        rows = page["values"]
        _check(page["total"] == cursor + index + 1 and len(rows) == index + 1
               and page["isLast"] is True and len({r["id"] for r in rows}) == len(rows),
               "missing or ambiguous Jira edit")
        if index:
            observed = self._events(job)
            _check(observed["edit-receipt"] == observed["transition"]
                   and observed["edit-receipt"]["evidence"] == digest(rows[:index]),
                   "previous native edit changed")
        previous = plan["before"]
        for row, step in zip(rows, plan["steps"]):
            self._native_change(row, previous, step)
            previous = step["target"]
        item, fields, _, _ = self._issue(key)
        _check(item["authorized"] and key not in self.config["holds"] and item["dependencies_ready"]
               and self._guard(fields) == previous and rows[-1]["created"] == fields["updated"]
               and fields["updated"] != plan["updated"], "unexpected intermediate issue")
        operation = "transition" if index + 1 < len(plan["steps"]) else "comment"
        return dict(id=digest(job), operation=operation, native_id=rows[-1]["id"],
                    evidence=digest(rows), source=item["source"], comment=digest(self._message(job)))

    def comment_authorization(self, job):
        """Return the verified next phase only until its first reservation."""
        events = self._events(job)
        for name in ("edit", "transition"):
            proof = events.get(name + "-receipt")
            if proof and proof["operation"] not in events:
                return proof
        return None

    def _advance(self, client, job, events):
        """Observe attempted steps. Only newly reserved effects cross the wire."""
        key = job["outcome"]
        plan = events["plan"]
        for i, step in enumerate(plan["steps"]):
            name = step["name"]
            if i + 1 < len(plan["steps"]) and "transition" in events:
                _check(name + "-receipt" in events, "missing edit receipt")
                continue
            proof = self._verify_step(job, plan, i)
            if name + "-receipt" not in events:
                events = self._events(job, name + "-receipt", proof)
            _check(proof == self.comment_authorization(job), "altered native receipt")
            action = proof["operation"]
            permissions = self._permissions()
            if action == "transition":
                following = plan["steps"][i + 1]
                self._tool(client, following)
                item, fields, _, _ = self._issue(key)
                intent = job["packet"]["intent"]
                change = self._change(key, fields, intent["projection"], None, permissions)
                _check(change["transition"] == following["args"]["transition"]
                       and item["source"] == proof["source"], "transition changed")
            _check(self.authorize(deepcopy(job)) is True
                   and self.authorize_comment(deepcopy(job), deepcopy(proof)) is True,
                   "missing independent continuation grant")
            _check(self._verify_step(job, plan, i) == proof, "Jira state changed again")
            events = self._events(job, action, proof)
            _check(self.authorize(deepcopy(job)) is True, "writer revoked")
            if action == "transition":
                self._send_step(client, key, following)
            else:
                self._comment(client, job)

    def _comment(self, client, job):
        if self.writer:
            ident = self.config["routes"][job["outcome"]]["id"]
            _post(self.writer, ident, {"update": {"comment": [{"add": {"body": _body(self._message(job))}}]}})
            return
        client.invoke("addCommentToJiraIssue", cloudId=self.reader.cloud,
                      issueIdOrKey=self.config["routes"][job["outcome"]]["id"],
                      commentBody=json.dumps(_body(self._message(job))), contentFormat="adf")

    def _split(self, client, job, change, fields):
        plan = self._plan(job, change, fields)
        if not plan["steps"]:
            self._comment(client, job)
            return
        _check(self.ledger and self.authorize_comment, "split Jira delivery unavailable")
        for step in plan["steps"]:
            self._tool(client, step)
        key = job["outcome"]
        plan.update(cursor=self._history_page(key, 0)["total"], updated=fields["updated"])
        self._permitted(job, self._issue(key)[0])
        events = self._events(job, "plan", plan)  # also consumes the first step
        first = plan["steps"][0]
        _check(self.authorize(deepcopy(job)) is True, "writer revoked")
        self._send_step(client, key, first)
        self._advance(client, job, events)

    def recover_comment(self, job):
        """Supervisor-only continuation. Neither the initial edit nor a comment is retried."""
        if not (self.authorize and self.authorize_comment and self.ledger):
            return None
        self._validate(job)
        events = self._events(job)
        if "plan" not in events or "comment" in events:
            return None
        _check(self.authorize(deepcopy(job)) is True, "Jira continuation revoked")
        self.reader._verify()
        if self.writer:
            self._advance(None, job, events)
        else:
            with cloud._writer(self.config) as client:
                self.reader._oauth(client)
                self._advance(client, job, events)
        return self.readback(job)

    def _permitted(self, job, item):
        _check(item["authorized"] and not item["held"] and item["dependencies_ready"]
               and job["packet"]["intent"]["source"] == item["source"]
               and self.authorize and self.authorize(deepcopy(job)) is True, "delivery no longer authorized")

    def apply(self, job, intent):
        _check(self._validate(job) == intent, "intent changed")
        key, projection = job["outcome"], intent["projection"]
        self.reader._verify()
        item, fields, marker, _ = self._issue(key)
        if marker and marker["text"] == self._message(job):
            return self.readback(job)
        _check(self.authorize and item["authorized"] and not item["held"] and item["dependencies_ready"]
               and item["source"] == intent["source"], "ineligible or stale projection")
        if projection["state"] == "accepted":
            prior = item["projection"]
            _check(prior and prior["state"] == "acceptance"
                   and prior["candidate"] == projection["candidate"]
                   and prior["last_result"] == projection["last_result"], "no current acceptance")
            decisions = [reply["decision"] for reply in item["replies"]
                         if reply["question"] == prior["question"]["id"]
                         and reply["revision"] == prior["candidate"]
                         and reply["decision"] in ("accept", "reject")]
            _check(decisions == ["accept"], "no unambiguous acceptance")
        permissions = self._permissions()
        body = _body(self._message(job))
        change = self._change(key, fields, projection, body, permissions)
        ident = self.config["routes"][key]["id"]
        if self.writer:
            self._permitted(job, self._issue(key)[0])
            if change.get("split") or change.get("separate_comment"):
                self._split(None, job, change, fields)
            else:
                _post(self.writer, ident, change)
        else:
            with cloud._writer(self.config) as client:
                self.reader._oauth(client)
                self._permitted(job, self._issue(key)[0])
                self._split(client, job, change, fields)
        return self.readback(job)

    def readback(self, job):
        intent = self._validate(job)
        self.reader._verify()
        item, _, marker, valid = self._issue(job["outcome"])
        if (not valid or not marker or marker["text"] != self._message(job)
                or item["projection"] != intent["projection"]):
            return None
        phases = self._events(job)
        if phases and "comment" not in phases:
            return None
        return dict(deepcopy(job), status="pass", native_id=marker["id"], evidence=digest(marker),
                    observed=dict(intent, projection=item["projection"]))
