"""Opt-in Jira Cloud projection for the delivery engine.

Supply the private CloudJira configuration plus repository, generation, signing_key
(path to a private JSON string of 64 random hex digits), roles (worker names and
human accountId to owners keys), states (writable engine states to active status
IDs), transitions (source status ID to {target status ID: transition ID}),
human_only (untouchable status IDs), holds (issue keys), and routes keyed by
issue key. Each route pins id, revision, criterion, expected, authorized (bool),
owner (initial role), status (initial ID), question (or null), and dependencies
(inward Blocks key to [issue ID, excluded status ID, updated]). Optional work_owner
is the engine owner alias for open work, defaulting to owner. Map acceptance to
the review stage. A verified accept reply never advances the native Jira status.

The existing Agents OAuth connection submits at most one fields-object edit
or transition, rechecks the result and authorization, then posts one signed
comment. Never replace the labels collection. A native write_credential in the
reader's format instead submits the complete change in one request. Combined
status and owner changes require a suitable transition screen. A partial write
remains pending for reconciliation without retry. The supervisor holds the writer
lock and supplies authorize(job), verifying the pending reservation and current
grant at the mutation boundary. Omitting this callback disables all writes.
Recovery calls readback only. No installation, board administration or release.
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


class DeliveryJira:
    def __init__(self, config, *, authorize=None):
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
        for comment in comments:
            lines = comment["text"].split("\n")
            if comment["author"] == "agents" and (lines[-1].startswith("Delivery · ")
                                                    or lines[0].startswith("State · ")):
                _check(lines[-1].startswith("Delivery · "), "missing delivery signature")
                token, signature = lines[-1].removeprefix("Delivery · ").split(" ")
                _check(comment["plain"] and token not in tokens
                       and hmac.compare_digest(self._signature(key, token, lines[:-1]), signature),
                       "untrusted delivery history")
                tokens.add(token)
                # A new marker closes the prior reply window. Keep its verified replies
                # visible so the engine can revoke a changed or deleted decision.
                projection, marker = _decode(lines[:-1]), comment
            elif (projection and projection["question"] and comment["author"] == "human"
                  and comment["plain"] and int(comment["id"]) > int(marker["id"])):
                question, revision = projection["question"]["id"], projection["candidate"]
                actions = ("accept", "reject") if projection["state"] == "acceptance" else ("proceed",)
                for decision in actions:
                    if comment["text"] == f"{decision} {question} {revision}":
                        replies.append(dict(id=comment["id"], author=self.config["human"],
                                            verified=True, question=question,
                                            revision=revision, decision=decision))
        return projection, marker, replies

    def _source(self, key, fields, comments):
        c = self.config
        return digest([c["site"], c["project_id"], c["generation"], key, c["routes"][key],
                       fields, comments])

    def _issue(self, key, *, after_edit=None):
        c, reader = self.config, self.reader
        route = c["routes"][key]
        path = "issue/" + route["id"]
        names = ["project", "status", "updated", "assignee", "labels", "issuelinks",
                 "summary", "description"]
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
        if after_edit is not None:
            # No other comment or dependency change may be folded into this reservation.
            intent, before = after_edit
            _check(self._source(key, before, comments) == intent["source"]
                   and fields["updated"] != before["updated"] and ready, "concurrent issue change")
            _check(self._matches_edit(intent["projection"], before, fields), "incomplete Jira edit")
        source = self._source(key, fields, comments)
        item = dict(id=key, revision=route["revision"], criterion=route["criterion"],
                    expected=route["expected"], owner=route.get("work_owner", route["owner"]),
                    authorized=route["authorized"], held=key in c["holds"] or not valid,
                    dependencies_ready=ready, source=source, projection=projection,
                    question=route.get("question"), replies=replies if valid else [])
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

    def _status(self, projection):
        state = projection["state"]
        _check(state in ("active", "decision", "held", "open", "investigation", "acceptance", "accepted"),
               "unknown projection")
        # Even after a decision the native approval transition remains human-only.
        return self.config["states"]["acceptance" if state == "accepted" else state]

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
                   and editable <= matches[0]["fields"].keys(), "wrong transition or screen")
            change["transition"] = {"id": transition}
        return change

    def _matches_edit(self, projection, before, fields):
        c = self.config
        role = c["roles"][projection["owner"]]
        status = self._status(projection)
        labels = list(before["labels"])
        old = self.reader._owner(before)
        if not c["field"] and role != old:
            labels.remove(c["owners"][old])
            labels.append(c["owners"][role])
        return (fields["status"]["id"] == status and fields["status"]["name"] == c["active"][status]
                and fields["status"]["statusCategory"]["key"] in ("new", "indeterminate")
                and self.reader._owner(fields) == role
                and self.reader._account(fields["assignee"]) == (
                    "human" if projection["owner"] == c["human"] else "agents")
                and fields["assignee"].get("active") is True
                and all(fields[name] == before[name] for name in ("summary", "description", "issuelinks"))
                and sorted(fields["labels"]) == sorted(labels))

    def _oauth_edit(self, client, job, change, before):
        """Require the pinned connector dialect. An uncertain mutation ends this attempt."""
        key = job["outcome"]
        update = {name: value for name, value in change["update"].items() if name != "comment"}
        args = {name: change[name] for name in ("transition", "fields") if name in change}
        if not args and not update:
            return
        if "transition" in args:
            tool = "transitionJiraIssue"
            if update:
                args["update"] = update
        else:
            _check(not update, "OAuth edit cannot safely replace labels")
            tool = "editJiraIssue"
        _check(isinstance(client.tools, dict) and tool in client.tools, "missing OAuth mutation tool")
        properties = client.tools[tool]["inputSchema"]["properties"]
        _check(all(properties[name]["type"] == "object" for name in args)
               and ("transition" not in args
                    or properties["transition"]["properties"]["id"]["type"] == "string"),
               "unsupported Jira field schema")
        client.invoke(tool, cloudId=self.reader.cloud, issueIdOrKey=self.config["routes"][key]["id"],
                      **args)
        # Never retry this command or add a comment on a partial, stale or ambiguous edit.
        self._issue(key, after_edit=(job["packet"]["intent"], before))
        _check(self.authorize(deepcopy(job)) is True, "authorization changed after Jira edit")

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
        permissions = (self.writer or self.reader)._verify()
        _check(permissions["ADD_COMMENTS"], "comment permission missing")
        body = _body(self._message(job))
        change = self._change(key, fields, projection, body, permissions)
        ident = self.config["routes"][key]["id"]
        if self.writer:
            _check(self.reader.cloud == self.writer.cloud and self.reader.auth != self.writer.auth,
                   "unverified writer credential")
            self._permitted(job, self._issue(key)[0])
            _post(self.writer, ident, change)
        else:
            with cloud._writer(self.config) as client:
                self.reader._oauth(client)
                self._permitted(job, self._issue(key)[0])
                self._oauth_edit(client, job, change, fields)
                client.invoke("addCommentToJiraIssue", cloudId=self.reader.cloud,
                              issueIdOrKey=ident, commentBody=json.dumps(body), contentFormat="adf")
        return self.readback(job)

    def readback(self, job):
        intent = self._validate(job)
        self.reader._verify()
        item, _, marker, valid = self._issue(job["outcome"])
        if (not valid or not marker or marker["text"] != self._message(job)
                or item["projection"] != intent["projection"]):
            return None
        return dict(deepcopy(job), status="pass", native_id=marker["id"], evidence=digest(marker),
                    observed=dict(intent, projection=item["projection"]))
