"""Deterministic planning and durable fixture execution."""

from contextlib import contextmanager
from copy import deepcopy
import fcntl
from hashlib import sha256
import json
import math
import os
import sqlite3

from ..models import Refused


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return sha256(_json(value).encode()).hexdigest()


def _label(value):
    return type(value) is str and bool(value.strip()) and value == value.strip() and value.isprintable()


def _integer(value):
    return type(value) is int and value >= 0


def _time(clock):
    value = clock()
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("clock must return finite epoch seconds")
    return value


def make_config(project="demo"):
    """Return a fresh, JSON-compatible fixture configuration."""
    columns = ["open", "active", "held", "investigation", "acceptance", "accepted"]
    return {
        "mode": "fixture", "project": project,
        "identity": {"site": "fixture", "repository": project, "root": "."},
        "revision": "prd-1",
        "approval": {"revision": "prd-1", "owner_verified": True, "recorder_verified": True},
        "policy": {"version": "1", "max_repairs": 1, "investigation_seconds": 3600},
        "capacity": {"slots": 2, "budget": 0, "max_actions": 32},
        "proposal_limit": 8, "next_check_seconds": 60, "human": "owner",
        "permissions": ["worker", "tracker"], "holds": [],
        "automation_identity": "fixture-agent",
        "board": {"columns": columns,
                  "categories": {stage: "indeterminate" for stage in columns}
                  | {"open": "new", "accepted": "done"},
                  "transitions": {stage: [other for other in columns if other != stage]
                                  for stage in columns}},
        "outcomes": [{
            "id": "seat", "owner": "developer", "revision": "candidate-1",
            "criteria": [{"id": "seat-limit", "expected": "one seat granted",
                          "evidence": ["check"], "scope": "seat"}],
        }],
    }


class Store:
    """One private SQLite ledger per immutable project identity."""

    def __init__(self, path, project):
        if not _label(project):
            raise ValueError("invalid project")
        self.path = os.path.realpath(path)
        self.project = project
        os.close(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600))
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS ledger (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS scans (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO ledger VALUES (1, ?)", (_json({
                "project": project, "identity": None, "spec": None, "cursor": None,
                "events": {}, "outcomes": {}, "operations": {}, "sequence": 0,
                "heartbeat": None, "alert": False, "unknown": [],
            }),))
            if self._load(db)["project"] != project:
                raise ValueError("store belongs to a different project")

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path)
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    @contextmanager
    def _scan_lock(self):
        fd = os.open(self.path + ".scan", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True
        finally:
            os.close(fd)

    def _load(self, db):
        return json.loads(db.execute("SELECT body FROM ledger WHERE id=1").fetchone()[0])

    def _read(self):
        with self._db() as db:
            return self._load(db)

    def _save(self, state, *, pulse=False, scan=None):
        with self._db() as db:
            state["alert"] = False if pulse else self._load(db)["alert"]
            db.execute("UPDATE ledger SET body=? WHERE id=1", (_json(state),))
            if scan is not None:
                db.execute("INSERT INTO scans VALUES (?, ?)", (scan["report"]["scan_id"], _json(scan)))

    def replay(self, scan_id):
        with self._db() as db:
            row = db.execute("SELECT body FROM scans WHERE id=?", (scan_id,)).fetchone()
        if row is None:
            plan = self._read().get("plans", {}).get(scan_id)
            if plan is None:
                raise KeyError(scan_id)
            return select(**plan)
        record = json.loads(row[0])
        if _digest(_without_digest(record["report"])) != record["report"]["digest"]:
            raise ValueError("scan report digest mismatch")
        selection = select(**record["inputs"])
        if selection != record["report"]["selection"]:
            raise ValueError("replayed selection mismatch")
        return selection

    def evidence(self, outcome_id):
        state = self._read()
        outcome = deepcopy(state["outcomes"][outcome_id])
        outcome["reservations"] = [
            op for op in state["operations"].values() if op["reservation"]["outcome"] == outcome_id
        ]
        return outcome

    def watch(self, clock, max_age=60):
        """Emit at most one alert until a new scan starts."""
        if not _integer(max_age):
            raise ValueError("invalid watchdog age")
        now = _time(clock)
        with self._db() as db:
            state = self._load(db)
            heartbeat = state["heartbeat"]
            if state["alert"] or (heartbeat is not None and now - heartbeat <= max_age):
                return None
            state["alert"] = True
            db.execute("UPDATE ledger SET body=? WHERE id=1", (_json(state),))
            return {"project": self.project, "kind": "scheduler_stalled",
                    "heartbeat": heartbeat, "time": now}


def _without_digest(report):
    return {key: value for key, value in report.items() if key != "digest"}


def select(snapshot, proposals, policy, capacity):
    """Rank independent, affordable proposals using only recorded inputs."""
    value_weight = policy.get("value_weight", 1)
    cost_weight = policy.get("cost_weight", 0)
    if not _integer(value_weight) or not _integer(cost_weight):
        raise ValueError("invalid selection weights")
    result = {"selected": [], "deferred": [], "held": []}
    gaps = {(gap["outcome"], gap["criterion"]): gap for gap in snapshot.get("gaps", [])}
    active = snapshot.get("inflight", [])
    workers = {item["worker"] for item in active}
    scopes = {item["scope"] for item in active}
    slots = capacity["slots"] - len(active)
    remaining = capacity["budget"] - snapshot.get("budget_used", 0)
    actions = capacity["max_actions"] - snapshot.get("actions_used", 0)
    candidates = []
    counts = {}
    for proposal in proposals:
        if isinstance(proposal, dict) and _label(proposal.get("id")):
            counts[proposal["id"]] = counts.get(proposal["id"], 0) + 1
    for proposal in proposals:
        if not isinstance(proposal, dict):
            result["held"].append({"id": "", "reason": "invalid proposal"})
            continue
        key = proposal.get("outcome"), proposal.get("criterion")
        proposal_id = proposal.get("id")
        if not all(_label(value) for value in (*key, proposal_id)):
            result["held"].append({"id": "", "reason": "invalid proposal identity"})
            continue
        deferral = {"id": proposal_id}
        gap = gaps.get(key)
        if counts[proposal_id] != 1 or gap is None or not _valid_proposal(proposal, gap):
            result["held"].append({**deferral, "reason": "duplicate, stale or invalid proposal"})
            continue
        required = gap.get("requires", []) + proposal.get("requires", [])
        if any([gap["outcome"], criterion] not in snapshot.get("passed", []) for criterion in required):
            result["deferred"].append({**deferral, "reason": "prerequisite missing"})
            continue
        candidates.append((proposal, gap))
    chosen = set()
    for proposal, gap in sorted(candidates, key=lambda pair: (
        cost_weight * pair[0]["cost"] - value_weight * pair[0].get("value", 0),
        pair[0]["cost"], pair[0]["id"],
    )):
        proposal_id = proposal["id"]
        key = gap["outcome"], gap["criterion"]
        available = [
            worker for worker, capabilities in sorted(snapshot.get("capabilities", {}).items())
            if gap["action"] in capabilities and worker not in gap.get("exclude", [])
            and proposal.get("worker", worker) == worker
        ]
        worker = next((name for name in available if name not in workers), None)
        if not available:
            result["held"].append({"id": proposal_id, "reason": "missing independent capability"})
        elif not worker or gap["scope"] in scopes or key in chosen:
            result["deferred"].append({"id": proposal_id, "reason": "conflict or redundant"})
        elif slots <= 0 or actions <= 0 or proposal["cost"] > remaining:
            result["deferred"].append({"id": proposal_id, "reason": "capacity or budget"})
        else:
            result["selected"].append({
                **gap, "proposal": proposal_id, "worker": worker, "cost": proposal["cost"],
                "information": proposal["information"], "stop": proposal["stop"],
            })
            chosen.add(key)
            scopes.add(gap["scope"])
            workers.add(worker)
            slots -= 1
            actions -= 1
            remaining -= proposal["cost"]
    for key in ("deferred", "held"):
        result[key].sort(key=lambda record: (record["id"], record["reason"]))
    return result


def _valid_proposal(proposal, gap):
    required = proposal.get("requires", [])
    return (
        proposal.get("action") == gap["action"]
        and proposal.get("revision", gap["revision"]) == gap["revision"]
        and proposal.get("expected", gap["expected"]) == gap["expected"]
        and all(_label(proposal.get(key)) for key in ("information", "stop"))
        and _integer(proposal.get("cost")) and _integer(proposal.get("value", 0))
        and ("worker" not in proposal or _label(proposal["worker"]))
        and isinstance(required, list) and all(_label(item) for item in required)
    )


def _validate(config, store):
    approval = config.get("approval", {})
    revision = config.get("revision")
    if (config.get("mode") != "fixture" or config.get("project") != store.project
            or not _label(revision) or not isinstance(approval, dict)
            or approval.get("revision") != revision
            or approval.get("owner_verified") is not True
            or approval.get("recorder_verified") is not True):
        raise ValueError("fixture mode and exact verified PRD approval required")
    identity = config["identity"]
    if not isinstance(identity, dict) or not all(_label(identity.get(key))
                                                for key in ("site", "repository", "root")):
        raise ValueError("incomplete project identity")
    if (not all(_integer(config["capacity"].get(key)) for key in ("slots", "budget", "max_actions"))
            or not all(_integer(config.get(key)) for key in ("proposal_limit", "next_check_seconds"))
            or not all(_integer(config["policy"].get(key))
                       for key in ("max_repairs", "investigation_seconds"))
            or not _label(config["policy"].get("version")) or not _label(config.get("human"))
            or not isinstance(config.get("permissions"), list)
            or not isinstance(config.get("holds", []), list)
            or not all(_label(item) for item in config.get("holds", []))
            or not all(_integer(config["policy"].get(key, default))
                       for key, default in (("value_weight", 1), ("cost_weight", 0)))):
        raise ValueError("invalid policy, permissions or capacity")
    outcomes = {}
    for spec in config["outcomes"]:
        key = spec.get("id")
        if not all(_label(spec.get(field)) for field in ("id", "owner", "revision")) or key in outcomes:
            raise ValueError("invalid outcome")
        criteria = {}
        for criterion in spec["criteria"]:
            cid = criterion.get("id")
            evidence = criterion.get("evidence")
            if (not all(_label(criterion.get(field)) for field in ("id", "expected", "scope"))
                    or cid in criteria or not isinstance(evidence, list) or not evidence
                    or not all(_label(requirement) for requirement in evidence)):
                raise ValueError("invalid frozen criterion")
            criteria[cid] = {
                "spec": deepcopy(criterion), "next": "check", "history": [],
                "repairs": 0, "authors": {}, "investigation": None,
                "candidate": spec["revision"],
            }
        if not criteria:
            raise ValueError("outcome requires criteria")
        for cid, criterion in criteria.items():
            required = criterion["spec"].get("requires", [])
            gates = criterion["spec"].get("gates", [])
            if (not isinstance(required, list)
                    or any(not _label(dep) or dep == cid or dep not in criteria for dep in required)
                    or not isinstance(gates, list) or not all(_label(gate) for gate in gates)):
                raise ValueError("invalid criterion prerequisites or evidence gates")
        question = spec.get("question")
        if question is not None and (
            not isinstance(question, dict)
            or not all(_label(question.get(key)) for key in ("id", "recommendation", "tradeoff", "waiting"))
        ):
            raise ValueError("invalid decision question")
        outcomes[key] = {
            "spec": deepcopy(spec), "revision": spec["revision"], "criteria": criteria,
            "paused": False, "accepted": False, "question": deepcopy(question), "decisions": [],
        }
    return identity, outcomes


def _question(outcome):
    if outcome["question"] is not None:
        return outcome["question"]
    if _all_passed(outcome) and not outcome["accepted"]:
        return {
            "id": f'{outcome["spec"]["id"]}:accept:{_candidate(outcome)}',
            "recommendation": "Accept the verified candidate",
            "tradeoff": "Review the evidence before accepting",
            "waiting": "Acceptance remains open",
        }
    return None


def _all_passed(outcome):
    return all(criterion["next"] == "passed" for criterion in outcome["criteria"].values())


def _candidate(outcome):
    candidates = {criterion["candidate"] for criterion in outcome["criteria"].values()}
    return next(iter(candidates)) if len(candidates) == 1 else outcome["revision"]


def _decision(event, outcome, config):
    question = _question(outcome)
    if (question is None and event.get("decision") in ("pause", "resume")
            and not outcome["accepted"]):
        question = {"id": f'{outcome["spec"]["id"]}:pause:{outcome["revision"]}'}
    if (event.get("author") != config["human"] or event.get("verified") is not True
            or question is None or event.get("question") != question["id"]
            or event.get("edited", False) is not False
            or event.get("revision") != _candidate(outcome)):
        return False
    decision = event.get("decision")
    if decision == "pause":
        outcome["paused"] = True
    elif decision == "resume" and outcome["paused"]:
        outcome["paused"] = False
    elif decision == "proceed" and outcome["question"] and not outcome["paused"]:
        outcome["question"] = None
    elif (decision == "accept" and _all_passed(outcome) and not outcome["question"]
          and not outcome["paused"] and outcome.get("rejected") != outcome["revision"]):
        outcome["accepted"] = True
    elif decision == "reject" and not outcome["question"] and _all_passed(outcome):
        outcome["paused"] = True
        outcome["accepted"] = False
        outcome["rejected"] = outcome["revision"]
        outcome["question"] = deepcopy(question)
    else:
        return False
    outcome["decisions"].append(deepcopy(event))
    return True


def _intake(state, page, config, report):
    if (not isinstance(page, dict) or page.get("complete") is not True
            or not _label(page.get("cursor")) or not isinstance(page.get("events"), list)):
        raise ValueError("incomplete tracker snapshot")
    incoming = {}
    for event in page["events"]:
        if (not isinstance(event, dict)
                or not all(_label(event.get(key)) for key in ("id", "outcome", "revision", "kind"))
                or event.get("project") != state["project"] or event["outcome"] not in state["outcomes"]):
            raise ValueError("invalid or foreign tracker event")
        earlier = incoming.get(event["id"], state["events"].get(event["id"]))
        if earlier is not None and earlier != event:
            raise ValueError("conflicting tracker event")
        incoming[event["id"]] = event
    for event_id, event in incoming.items():
        if event_id in state["events"]:
            continue
        state["events"][event_id] = event
        outcome = state["outcomes"][event["outcome"]]
        if event["kind"] == "decision":
            if not _decision(event, outcome, config):
                report["errors"].append("unverified decision: " + event_id)
        elif event["kind"] == "revision":
            if (event.get("verified") is not True or event.get("previous_revision") != outcome["revision"]
                    or event["revision"] == outcome["revision"]
                    or event["revision"] in outcome.get("superseded", [])):
                report["errors"].append("unverified revision: " + event_id)
                continue
            outcome.setdefault("superseded", []).append(outcome["revision"])
            _change_candidate(outcome, event["revision"])
            outcome["question"] = deepcopy(outcome["spec"].get("question"))
        elif event["kind"] == "status":
            status = event.get("status")
            if event["revision"] == outcome["revision"] and event.get("verified") is True:
                outcome["unknown"] = status not in config.get(
                    "known_statuses", ["open", "active", "held", "acceptance", "accepted", "investigation"],
                )
                outcome["unknown_status"] = status if outcome["unknown"] and _label(status) else None
        else:
            report["errors"].append("unknown event kind: " + event_id)
    unknown = sorted({outcome["unknown_status"] for outcome in state["outcomes"].values()
                      if outcome.get("unknown_status")})
    report["unknown"] = sorted(set(unknown) - set(state["unknown"]))
    state["unknown"] = unknown
    state["cursor"] = page["cursor"]


def _change_candidate(outcome, revision, preserve=None):
    outcome["revision"] = revision
    outcome["accepted"] = False
    for cid, criterion in outcome["criteria"].items():
        criterion["candidate"] = revision
        if cid != preserve and criterion["next"] != "refused":
            criterion.update(next="check", repairs=0, authors={}, investigation=None)


def _open_operations(state, channel):
    return [op for op in state["operations"].values()
            if op["channel"] == channel and op["state"] in ("sending", "held", "received")]


def _gaps(state, config):
    inflight = _open_operations(state, "worker")
    gaps = []
    passed = []
    for oid, outcome in sorted(state["outcomes"].items()):
        for cid, criterion in sorted(outcome["criteria"].items()):
            action = criterion["next"]
            if action == "passed":
                passed.append([oid, cid])
            if (action not in ("check", "repair", "review", "retest") or outcome["paused"]
                    or outcome["unknown"] or outcome["question"] or outcome["accepted"]
                    or oid in config.get("holds", [])
                    or any(op["reservation"]["outcome"] == oid and op["reservation"]["criterion"] == cid
                           for op in inflight)):
                continue
            authors = criterion["authors"]
            exclude = []
            if action in ("review", "retest"):
                exclude = [worker for role, worker in authors.items() if role in ("repair", "review")]
            spec = criterion["spec"]
            references = [receipt["evidence"] for receipt in criterion["history"]
                          if (receipt["revision"] == outcome["revision"]
                              or receipt.get("candidate") == outcome["revision"])]
            gaps.append({
                "outcome": oid, "criterion": cid, "revision": outcome["revision"], "action": action,
                "expected": spec["expected"], "scope": spec["scope"], "evidence": spec["evidence"],
                "references": references, "exclude": sorted(set(exclude)),
                "generation": len(criterion["history"]), "requires": spec.get("requires", []),
                "gates": spec.get("gates", []),
            })
    return gaps, passed, inflight


def _capabilities(value):
    if not isinstance(value, dict):
        return {}
    return {
        worker: sorted(set(capabilities)) for worker, capabilities in value.items()
        if _label(worker) and isinstance(capabilities, list) and all(_label(cap) for cap in capabilities)
    }


def _reserve(state, channel, fields, packet, cost=0):
    key = _digest([state["project"], channel, fields["outcome"], fields["criterion"],
                   fields["action"], fields["revision"], fields["generation"], state["spec"]])
    if key in state["operations"]:
        return None
    reservation = {"id": key, "project": state["project"], **fields, "packet": deepcopy(packet)}
    operation = {"reservation": reservation, "channel": channel,
                 "state": "sending", "cost": cost, "receipts": []}
    state["operations"][key] = operation
    return operation


def _verified_receipt(operation, receipt):
    reservation = operation["reservation"]
    if (not isinstance(receipt, dict)
            or receipt.get("status") not in ("received", "pass", "fail", "refused")
            or not _label(receipt.get("native_id")) or not _label(receipt.get("evidence"))):
        return False
    try:
        _json(receipt)
        if _json({key: receipt[key] for key in reservation}) != _json(reservation):
            return False
    except (KeyError, TypeError, ValueError):
        return False
    history = operation["receipts"]
    if history and history[-1]["native_id"] != receipt["native_id"]:
        return False
    return (operation["channel"] != "tracker" or receipt["status"] != "pass"
            or _json(receipt.get("observed")) == _json(reservation["packet"]))


def _worker_result(state, operation, receipt, config, now):
    outcome = state["outcomes"][receipt["outcome"]]
    criterion = outcome["criteria"][receipt["criterion"]]
    criterion["history"].append(receipt)
    if outcome["revision"] != receipt["revision"]:
        return
    status, action = receipt["status"], receipt["action"]
    if status == "refused":
        criterion["next"] = "refused"
        return
    if status == "pass":
        criterion["authors"][action] = receipt["worker"]
        if action == "repair":
            candidate = receipt.get("candidate", outcome["revision"])
            if candidate != outcome["revision"]:
                outcome.setdefault("superseded", []).append(outcome["revision"])
                _change_candidate(outcome, candidate, preserve=receipt["criterion"])
            criterion["next"] = "review"
        else:
            criterion["next"] = "retest" if action == "review" else "passed"
        return
    if criterion["repairs"] < config["policy"]["max_repairs"]:
        criterion["repairs"] += 1
        criterion["next"] = "repair"
    else:
        criterion["next"] = "investigation"
        criterion["investigation"] = {
            "owner": outcome["spec"]["owner"],
            "deadline": now + config["policy"]["investigation_seconds"],
            "evidence": receipt["evidence"],
        }


def _observe(state, operation, receipt, config, now, report):
    reservation = operation["reservation"]
    key = reservation["id"]
    valid = _verified_receipt(operation, receipt)
    if valid and operation["channel"] == "worker":
        action = reservation["action"]
        candidate = receipt.get("candidate", reservation["revision"])
        outcome = state["outcomes"][reservation["outcome"]]
        gates = reservation["packet"].get("gates", [])
        proofs = receipt.get("proofs", {})
        if receipt["status"] == "pass" and (
            not _label(candidate)
            or (action != "repair" and candidate != reservation["revision"])
            or (action == "repair" and candidate in outcome.get("superseded", []))
            or (action in ("check", "retest") and gates and (
                not isinstance(proofs, dict) or any(not _label(proofs.get(gate)) for gate in gates)
            ))
        ):
            valid = False
    if not valid:
        if operation["state"] != "received":
            operation["state"] = "held"
        if key not in report["held"]:
            report["held"].append(key)
        return
    if receipt not in operation["receipts"]:
        operation["receipts"].append(deepcopy(receipt))
    status = receipt["status"]
    operation["state"] = status
    if status == "received":
        operation.setdefault("acknowledged_at", now)
    report["reconciled"].append(key)
    if status == "refused":
        report["held"].append(key)
    if status != "received" and operation["channel"] == "worker":
        _worker_result(state, operation, deepcopy(receipt), config, now)


def _tracker_intents(state, config, now):
    board = config.get("board")
    if board is not None:
        yield {"kind": "board", "outcome": "", "layout": deepcopy(board),
               "automation_identity": config.get("automation_identity", "")}
        if not any(
            operation["state"] == "pass" and operation["reservation"]["packet"] == {
                "kind": "board", "outcome": "", "layout": board,
                "automation_identity": config.get("automation_identity", ""),
            }
            for operation in state["operations"].values()
            if operation["channel"] == "tracker"
        ):
            return
    for oid, outcome in sorted(state["outcomes"].items()):
        if outcome["unknown"]:
            continue
        work = [op for op in _open_operations(state, "worker")
                if op["reservation"]["outcome"] == oid]
        criteria = list(outcome["criteria"].values())
        observations = [
            receipt for criterion in criteria for receipt in criterion["history"]
            if receipt["revision"] == outcome["revision"] or receipt.get("candidate") == outcome["revision"]
        ]
        question = _question(outcome)
        if (outcome["paused"] or outcome["unknown"] or oid in config.get("holds", [])
                or any(op["state"] == "held" for op in work)):
            status = "held"
        elif any(criterion["next"] == "refused" for criterion in criteria):
            status = "held"
        elif any(criterion["next"] == "investigation" for criterion in criteria):
            status = "investigation"
        elif outcome["accepted"]:
            status = "accepted"
        elif question:
            status = "acceptance" if _all_passed(outcome) else "open"
        elif any(op["state"] == "received" for op in work):
            status = "active"
        else:
            status = "open"
        card = {
            "kind": "card", "outcome": oid,
            "owner": config["human"] if question else outcome["spec"]["owner"],
            "revision": outcome["revision"], "status": status,
            "last_result": observations[-1]["evidence"] if observations else "No verified result",
            "next_action": (
                "readback" if work else "decision" if question else
                next((criterion["next"] for criterion in criteria if criterion["next"] != "passed"), "none")
            ),
            "question": question,
        }
        previous = outcome.get("projection")
        if (previous is None or previous["content"] != card
                or (status != "accepted" and previous["next_check"] <= now)):
            outcome["projection"] = {"content": card, "next_check": now + config["next_check_seconds"],
                                     "generation": 0 if previous is None else previous["generation"] + 1}
        yield {**card, "next_check": outcome["projection"]["next_check"]}


def _external(store, state, operation, invoke, config, now, report, *, sending=False):
    reservation = operation["reservation"]
    if sending:
        store._save(state)
        report["sent"].append(reservation["id"])
    try:
        receipt = invoke(deepcopy(reservation))
    except Exception:
        receipt = None
        report["errors"].append(("send: " if sending else "readback: ") + reservation["id"])
    _observe(state, operation, receipt, config, now, report)
    store._save(state)


def _model_batch(model, context, limit, report):
    report["model_calls"] += 1
    try:
        batch = model.propose(deepcopy(context), limit)
        if not isinstance(batch, list):
            raise ValueError("invalid model output")
        return json.loads(_json(batch[:limit]))
    except Refused:
        raise
    except Exception:
        report["errors"].append("invalid or unavailable model proposals")
        return []


def _project_tracker(store, state, tracker, config, now, report):
    if "tracker" not in config["permissions"]:
        return
    try:
        capabilities = tracker.capabilities()
    except Exception:
        report["errors"].append("tracker capabilities unavailable")
        return
    for intent in _tracker_intents(state, config, now):
        kind, oid = intent["kind"], intent["outcome"]
        supported = (capabilities.get(kind) is True if isinstance(capabilities, dict)
                     else isinstance(capabilities, list) and kind in capabilities)
        if not supported:
            report["errors"].append("missing tracker capability: " + kind)
            continue
        if any(op["channel"] == "tracker" and op["reservation"]["outcome"] == oid
               and op["state"] in ("sending", "held", "received", "refused", "fail")
               for op in state["operations"].values()):
            continue
        outcome = state["outcomes"].get(oid)
        generation = _digest(intent) if outcome is None else outcome["projection"]["generation"]
        operation = _reserve(state, "tracker", {
            "outcome": oid, "criterion": kind, "action": kind, "worker": "tracker",
            "revision": config["revision"] if outcome is None else outcome["revision"],
            "generation": generation,
        }, intent)
        if operation is not None:
            _external(store, state, operation,
                      lambda reservation: tracker.apply(reservation, deepcopy(intent)),
                      config, now, report, sending=True)


def scan_once(config, store, harness, model, tracker, clock):
    """Run one bounded scan using fixture adapters and a durable operation ledger."""
    identity, initial = _validate(config, store)
    now = _time(clock)
    with store._scan_lock() as locked:
        if not locked:
            return {"scan_id": None, "project": store.project, "errors": ["scan already running"],
                    "sent": [], "model_calls": 0, "billable_usage": 0}
        state = store._read()
        spec = _digest([config["revision"], config["outcomes"]])
        if state["identity"] is None:
            state["identity"] = identity
            state["spec"] = spec
            state["outcomes"] = initial
            for outcome in initial.values():
                outcome["unknown"] = False
        if state["identity"] != identity or state["spec"] != spec:
            raise ValueError("project binding or approved specification changed")
        state["sequence"] += 1
        state["heartbeat"] = now
        scan_id = _digest([store.project, state["sequence"]])
        report = {
            "scan_id": scan_id, "project": store.project, "time": now, "sent": [],
            "reconciled": [], "held": [], "errors": [], "unknown": [], "model_calls": 0,
            "simulated_cost": 0, "billable_usage": 0,
        }
        store._save(state, pulse=True)

        page_ok = False
        try:
            page = tracker.read(state["cursor"])
            _intake(state, page, config, report)
            store._save(state)
            page_ok = True
        except Exception:
            report["errors"].append("invalid or unavailable tracker snapshot")
            state = store._read()
        for channel, adapter in (("worker", harness), ("tracker", tracker)):
            if channel not in config["permissions"]:
                continue
            for operation in _open_operations(state, channel):
                _external(store, state, operation, adapter.readback, config, now, report)
                if (channel == "worker" and operation["state"] == "received"
                        and now - operation["acknowledged_at"] >= config["next_check_seconds"]):
                    operation["state"] = "held"
                    key = operation["reservation"]["id"]
                    if key not in report["held"]:
                        report["held"].append(key)

        gaps, passed, inflight = _gaps(state, config)
        prior = [op for op in state["operations"].values() if op["channel"] == "worker"]
        capacity = config["capacity"]
        snapshot = {
            "time": now, "gaps": gaps, "passed": passed, "capabilities": {},
            "budget_used": sum(op["cost"] for op in prior), "actions_used": len(prior),
            "inflight": [{"worker": op["reservation"]["worker"],
                          "scope": op["reservation"]["packet"]["scope"]} for op in inflight],
        }
        proposals = []
        if (page_ok and "worker" in config["permissions"] and gaps and config["proposal_limit"]
                and len(inflight) < capacity["slots"] and len(prior) < capacity["max_actions"]
                and snapshot["budget_used"] <= capacity["budget"]):
            try:
                snapshot["capabilities"] = _capabilities(harness.capabilities())
            except Exception:
                report["errors"].append("worker capabilities unavailable")
            capability_gaps = [
                gap for gap in gaps if any(gap["action"] in capabilities and worker not in gap["exclude"]
                                           for worker, capabilities in snapshot["capabilities"].items())
            ]
            occupied = {item["scope"] for item in snapshot["inflight"]}
            busy_workers = {item["worker"] for item in snapshot["inflight"]}
            actionable = [
                gap for gap in capability_gaps if gap["scope"] not in occupied
                and all([gap["outcome"], dep] in passed for dep in gap["requires"])
                and any(worker not in busy_workers and worker not in gap["exclude"]
                        and gap["action"] in caps for worker, caps in snapshot["capabilities"].items())
            ]
            if actionable:
                # Isolate model refusals by outcome. Hold before the next scan, even
                # if this process exits during an unrelated delivery.
                for oid in sorted({gap["outcome"] for gap in actionable}):
                    group = [g for g in actionable if g["outcome"] == oid]
                    try:
                        batch = _model_batch(model, {
                            "project": store.project, "gaps": group,
                            "policy_version": config["policy"]["version"],
                        }, config["proposal_limit"], report)
                    except Refused:
                        hold = _digest([store.project, oid, group, "refused"])
                        for gap in group:
                            criterion = state["outcomes"][oid]["criteria"][gap["criterion"]]
                            criterion.update(next="refused", refusal=hold)
                        report["held"].append(hold)
                        store._save(state)
                    else:
                        proposals.extend(p for p in batch if isinstance(p, dict) and p.get("outcome") == oid)
            elif not capability_gaps:
                report["errors"].append("no independent worker capability for pending gaps")
        inputs = {"snapshot": snapshot, "proposals": proposals,
                  "policy": config["policy"], "capacity": capacity}
        report["selection"] = select(**inputs)
        state.setdefault("plans", {})[scan_id] = deepcopy(inputs)
        store._save(state)
        for intent in report["selection"]["selected"]:
            outcome = state["outcomes"][intent["outcome"]]
            criterion = outcome["criteria"][intent["criterion"]]
            if (outcome["revision"] != intent["revision"] or criterion["next"] != intent["action"]):
                continue
            fields = {key: intent[key] for key in (
                "outcome", "criterion", "revision", "worker", "action", "generation",
            )}
            packet = {
                **fields, "project": store.project, "workspace": identity["root"],
                "operation": intent["action"], "expected": intent["expected"],
                "evidence": intent["evidence"], "information": intent["information"],
                "stop": intent["stop"], "references": intent["references"], "scope": intent["scope"],
                "prd_sha256": config["revision"], "gates": intent["gates"],
            }
            operation = _reserve(state, "worker", fields, packet, intent["cost"])
            if operation is not None:
                report["simulated_cost"] += intent["cost"]
                _external(store, state, operation, lambda job: harness.send(job, job["packet"]),
                          config, now, report, sending=True)
        if page_ok:
            _project_tracker(store, state, tracker, config, now, report)
        report["cursor"] = state["cursor"]
        report["outcomes"] = {
            oid: {
                "revision": outcome["revision"], "verified": _all_passed(outcome),
                "accepted": outcome["accepted"], "question": _question(outcome),
                "paused": outcome["paused"],
                "criteria": {cid: criterion["next"] for cid, criterion in outcome["criteria"].items()},
            }
            for oid, outcome in state["outcomes"].items()
        }
        report["digest"] = _digest(report)
        del state["plans"][scan_id]
        store._save(state, scan={"inputs": inputs, "report": report})
        return report
