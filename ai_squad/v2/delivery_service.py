"""Opt-in replacement supervisor. Shadow compares without delivery or initialization."""
import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
from types import SimpleNamespace
import re
import sqlite3
import stat
import sys
import time

from . import delivery, epics, intake, service, successor
from .broker import run_cycle
from .existing import ExistingChanges
from .delivery import DeliveryLedger, scan_once
from .delivery_jira import DeliveryJira
from .dispatch import digest
from .ephemeral import EphemeralWorker
from .handoff import inspect_queue
from .integration import GitHubIntegration
from .service import private, require


_SHA = r"[0-9a-f]{64}"


def _private(path, kind):
    info = path.lstat()
    require(path.resolve() == path and info.st_uid == os.getuid()
            and kind(info.st_mode) and not info.st_mode & 0o077, "unsafe delivery state")


def _folder(state, binding):
    generation = binding["engine"]["generation"]
    require(re.fullmatch(_SHA, generation) and state.name == binding["engine"]["project"],
            "invalid project generation")
    _private(state, stat.S_ISDIR)
    return state / ("delivery-" + generation)


def _manifest(binding):
    engine = binding["engine"]
    return dict(project=engine["project"], repository=engine["repository"],
                generation=engine["generation"], holds=sorted(binding["holds"]),
                binding=digest(binding))


def initialize(state, binding, *, historical=False):
    """Offline helper under both operator locks. Never called on startup or restart."""
    if not historical or binding["prd"].get("kind") == "interview":
        require(binding["prd"].get("kind") == "interview" and epics.groups(binding),
                "new projects require a completed interview and Jira epics")
        _coverage_policy(binding)
        service.approval(binding["gate"], binding["prd"], binding["engine"]["repository"],
                         project=state.name, owner=binding["jira"]["human"])
    folder = _folder(state, binding)
    folder.mkdir(mode=0o700)
    if not historical or binding["prd"].get("kind") == "interview":
        from .inspector import provision
        provision(binding, folder)
    DeliveryLedger(folder, state.name)
    EphemeralWorker(folder, binding["worker"])
    with (folder / "manifest.json").open("x") as output:
        os.fchmod(output.fileno(), 0o600)
        json.dump(_manifest(binding), output, sort_keys=True)
        output.flush()
        os.fsync(output.fileno())
    return folder


def _rows(state, project):
    """Mirror Ledger.rows using a read-only SQLite connection, even during comparison."""
    path = state / ("live-ledger-" + sha256(project.encode()).hexdigest() + ".sqlite3")
    _private(path, stat.S_ISREG)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("BEGIN")
        require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
                and db.execute("SELECT singleton,project FROM binding").fetchall() == [(1, project)],
                "unverified journal")
        rows = []
        for key, encoded, result in db.execute(
                "SELECT id,body,COALESCE(terminal, acknowledgment) FROM jobs ORDER BY rowid"):
            job = json.loads(encoded)
            receipt = json.loads(result) if result else None
            require(job["id"] == key and job["project"] == project
                    and (receipt is None or all(receipt[k] == v for k, v in job.items())),
                    "foreign reservation")
            rows.append((job, receipt))
        return rows


def _live(folder):
    path = folder / "leases.sqlite3"
    _private(path, stat.S_ISREG)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)], "damaged lease journal")
        return db.execute("SELECT count(*) FROM leases WHERE live=1").fetchone()[0]


def _archives(state, binding):
    """Read older immutable generation manifests and journals."""
    current = _folder(state, binding)
    archives = {}
    for folder in state.glob("delivery-*"):
        if folder == current:
            continue
        _private(folder, stat.S_ISDIR)
        manifest = private(folder / "manifest.json")
        require(folder.name == "delivery-" + manifest["generation"]
                and manifest["project"] == state.name and not _live(folder),
                "unsettled or foreign generation")
        rows = _rows(folder, state.name)
        holds = set(manifest["holds"])
        holds.update(job["outcome"] for job, _ in rows if job["action"] not in ("freeze", "input"))
        archives[manifest["generation"]] = manifest, rows, holds
    return archives


def _history(archives):
    records = {"delivery-" + generation: digest([manifest, rows])
               for generation, (manifest, rows, _) in archives.items()}
    holds = {key for _, _, keys in archives.values() for key in keys}
    return digest(records) if records else None, holds


def history(state, binding):
    """Preserve earlier holds and decisions even across changes in route membership."""
    return _history(_archives(state, binding))


def _verify(state, binding):
    return _verification(state, binding)[0]


def _can_investigate(binding):
    return any("investigate" in profile["capabilities"]
               for profile in binding.get("worker", {}).get("profiles", []))


def _coverage_policy(binding):
    """The reviewed adapter owns the proof directory. Workers have no write access."""
    policy = binding.get("acceptance")
    if "stage" not in binding and policy is None:
        return None
    require(isinstance(policy, dict) and set(policy) == {"directory", "requirements"}
            and isinstance(policy["directory"], str) and Path(policy["directory"]).is_absolute(),
            "missing acceptance evidence directory")
    rules = policy["requirements"]
    routes = binding["jira"]["routes"]
    expected = {key for key, route in routes.items()
                if route["authorized"] and key not in binding["holds"]
                and key not in binding["engine"].get("diagnostics", [])}
    require(isinstance(rules, dict) and set(rules) == expected and all(
        isinstance(names, list) and 0 < len(names) <= 12
        and all(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.-]{0,62}", name)
                and name == name.strip() for name in names)
        and len(set(names)) == len(names) for names in rules.values()),
        "incomplete acceptance evidence requirements")
    return policy


def _coverage_reader(binding):
    policy = _coverage_policy(binding)
    if policy is None:
        return None
    root = Path(policy["directory"])

    def version(path):
        info = path.lstat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def verify(job, receipt, *, final_fence=None):
        names = policy["requirements"][job["outcome"]]
        # Bind the full native receipt, frozen proof, approved specification and
        # ordered checklist. No identifier supplied by a worker becomes a path.
        scope = digest([binding["engine"]["approval"], names, job, receipt])
        try:
            _private(root, stat.S_ISDIR)
            path = root / (scope + ".json")
            observed = {root: version(root), path: version(path)}
            record = private(path)
            require(isinstance(record, dict) and set(record) == {"scope", "checks"}
                    and record["scope"] == scope and isinstance(record["checks"], dict)
                    and set(record["checks"]) <= set(names), "invalid evidence record")
            missing = []
            for name in names:
                entry = record["checks"].get(name)
                if (not isinstance(entry, dict) or set(entry) != {"status", "artifact"}
                        or entry["status"] != "pass" or not isinstance(entry["artifact"], str)
                        or not re.fullmatch(_SHA, entry["artifact"])):
                    missing.append(name)
                    continue
                artifact = root / entry["artifact"]
                _private(artifact, stat.S_ISREG)
                if artifact not in observed:
                    observed[artifact] = version(artifact)
                    require(0 < observed[artifact][2] <= 16 * 1024 * 1024
                            and service.file_hash(artifact) == entry["artifact"], "invalid artifact")
            # Cooperating writers hold the project lock. Also detect changes
            # across the artifact reads during a lock-free shadow comparison.
            token = digest(record)
            require(digest(private(path)) == token, "evidence changed during verification")
            # Finish expensive reads before the grant check. Only a bounded
            # metadata check remains under the exclusive project writer lock.
            if final_fence is not None and not final_fence():
                return None, names
            require(all(version(p) == stamp for p, stamp in observed.items()),
                    "evidence changed during grant verification")
            return (None if missing else token), missing
        except (OSError, ValueError, RecursionError, TypeError):
            return None, names

    verify.scope = lambda job, result: digest([
        binding["engine"]["approval"], policy["requirements"][job["outcome"]], job, result,
    ])
    def fingerprint(job, result):
        try:
            return digest(private(root / (verify.scope(job, result) + ".json")))
        except (OSError, ValueError, TypeError, RecursionError):
            return None

    verify.fingerprint = fingerprint
    return verify


def _verification(state, binding):
    _coverage_policy(binding)
    epics.groups(binding)
    engine, jira = binding["engine"], binding["jira"]
    project = state.name
    require(all(adapter[key] == engine[key]
                for adapter in (jira, binding["github"], binding["worker"])
                for key in ("project", "repository", "generation"))
            and engine["project"] == project and engine["human"] == jira["human"]
            and engine["approval"] == binding["prd"]["sha256"]
            and engine["capacity"] == binding["worker"]["capacity"]
            and set(binding["holds"]) == set(jira["holds"]), "crossed delivery binding")
    if engine.get("review_setups"):
        require(set(engine["review_setups"]) <= jira["routes"].keys(), "unbound review setup")
    if engine.get("review_corrections"):
        pins = set(engine["review_corrections"])
        require(pins <= jira["routes"].keys() and not pins.intersection(engine.get("review_supplements", {})),
                "unbound or competing review correction")
    if any(engine.get(field) for field in ("repair_failed_checks", "review_supplements",
                                          "frozen_retests", "review_corrections")):
        require({"publication", "review_app", "stage"} <= binding.keys(), "missing CI correction adapters")
    if engine.get("frozen_retests"):
        require("stage" in binding and set(engine["frozen_retests"]) <= jira["routes"].keys(),
                "unbound frozen retest")
    if "adoptions" in binding:
        from .existing import validate
        validate(binding)
    if "publication" in binding or "review_app" in binding:
        from .publication import Publisher
        from .reviewer import ReviewSubmission
        github = GitHubIntegration(binding["github"])
        publish = Publisher(github, engine, binding["publication"], None)
        review = ReviewSubmission(github, engine, binding["review_app"], None)
        if review.policy.get("require_repository_write"):
            require("app_identity" in publish.policy and "app_identity" in binding["stage"],
                    "write-capable review requires separate publisher and reviewer Apps")
        if "app_identity" in publish.policy or "app_identity" in binding["stage"]:
            require(binding["stage"]["app_identity"] == publish.policy["app_identity"]
                    and publish.policy["app_identity"]["app"] != review.policy["identity"]["app"]
                    and binding["stage"]["credential"] == publish.policy["credential"]
                    and publish.policy["credential"] != review.policy["key"], "crossed application roles")
        require(binding["stage"]["author"] == publish.policy["author"] == review.policy["author"]
                and binding["stage"]["routes"] == {
                    k: {field: route[field] for field in ("base", "criterion", "prefix")}
                    for k, route in publish.policy["routes"].items()
                }, "unbound publication or review")
    if "stage" in binding:
        from .stage import ProtectedStage
        stage = ProtectedStage(GitHubIntegration(binding["github"]), engine, binding["stage"], None)
        for key, route in stage.policy["routes"].items():
            target = jira["routes"][key]
            require(target["authorized"] is True and key not in binding["holds"]
                    and target["revision"] == route["base"] and target["criterion"] == route["criterion"],
                    "unbound stage route")
    diagnostics = engine.get("diagnostics", [])
    require(isinstance(diagnostics, list) and all(isinstance(key, str) and key in jira["routes"]
                                                  for key in diagnostics),
            "unbound diagnostic outcome")
    for key in ("prd", "handover"):
        doc = binding[key]
        if doc.get("kind") == "interview":
            service.approval(binding["gate"], doc, engine["repository"], project=project, owner=jira["human"])
        else:
            service.approval(binding["gate"], doc, engine["repository"] if key == "prd" else doc["repository"])
    queue = inspect_queue(binding["queue"])
    require(queue["project"] == project and not queue["unresolved_operations"]
            and queue["checkpoint"] == binding["checkpoint"], "legacy checkpoint changed")
    previous = _rows(state, project)
    archives = _archives(state, binding)
    prior, holds = _history(archives)
    unresolved = set(queue["pending_items"])
    unresolved.update(job["outcome"] for job, receipt in previous
                      if not receipt or receipt["status"] not in ("pass", "fail"))
    plans, enrollment = binding.get("successors", {}), binding.get("intake", {})
    require(isinstance(plans, dict) and isinstance(enrollment, dict)
            and plans.keys() <= jira["routes"].keys()
            and not plans.keys() & enrollment.keys(), "invalid successor binding")
    require(digest(previous) == binding["predecessor"] and prior == binding.get("history")
            and (holds | unresolved) <= set(jira["holds"]) | plans.keys(),
            "previous delivery or hold changed")
    def archived_ack(generation, job, receipt):
        mailbox = SimpleNamespace(path=state / ("delivery-" + generation) / "leases.sqlite3")
        _private(mailbox.path, stat.S_ISREG)
        return EphemeralWorker.closed_ack(mailbox, job, receipt)

    bridges = {}
    for key, pin in plans.items():
        try:
            generation, bridge = successor.verify(key, pin, binding, archives, archived_ack)
            aliases = {name for name, ident in binding.get("predecessor_issues", {}).items()
                       if ident == bridge["issue"]}
            other = unresolved | {item for old_generation, (_, _, keys) in archives.items()
                                  if old_generation != generation for item in keys}
            require(not ({key} | aliases) & other, "other history remains held")
            bridges[key] = bridge
        except (ValueError, OSError, KeyError, TypeError, AttributeError, RecursionError):
            continue
    held = _intake_holds(state, binding, previous, (holds | unresolved | plans.keys()) - bridges.keys(),
                         successors=bridges)
    return held, {key: bridge for key, bridge in bridges.items() if key not in held}


def _issue_ids(binding, previous, guarded, *, strict, successors):
    """Index durable predecessor facts independently of the current Jira keys."""
    routes = binding["jira"]["routes"]
    current = {key: route["id"] for key, route in routes.items()}
    ids = list(current.values())
    require(all(isinstance(ident, str) and re.fullmatch("[1-9][0-9]*", ident) for ident in ids)
            and len(set(ids)) == len(ids), "duplicate or invalid current issue identity")
    by_key = {key: {bridge["issue"]} for key, bridge in successors.items()}
    incomplete = set()
    for job, _ in previous:
        key, ident = job["outcome"], job["packet"].get("issue")
        if not isinstance(ident, str) or not re.fullmatch("[1-9][0-9]*", ident):
            incomplete.add(key)
            continue
        by_key.setdefault(key, set()).add(ident)
    pins = binding.get("predecessor_issues", {})
    require(isinstance(pins, dict) and pins.keys() <= guarded | by_key.keys() | incomplete,
            "unbound predecessor identity")
    for key, ident in pins.items():
        require(isinstance(ident, str) and re.fullmatch("[1-9][0-9]*", ident)
                and (key not in by_key or by_key[key] == {ident}), "crossed predecessor identity")
        by_key.setdefault(key, set()).add(ident)
    if strict:
        require((guarded | incomplete) <= by_key.keys(), "unresolved predecessor issue identity")
    by_id = {}
    for key, known in by_key.items():
        for ident in known:
            by_id.setdefault(ident, set()).add(key)
    return current, by_key, by_id, incomplete


def _intake_holds(state, binding, previous, guarded=(), *, successors=None):
    jira = binding["jira"]
    entries = binding.get("intake", {})
    require(isinstance(entries, dict), "invalid intake binding")
    strict = any(key in binding for key in ("intake", "predecessor_issues", "successors"))
    reasons = private(state / "last.json") if os.path.lexists(state / "last.json") else {}
    waiting = {key for key, reason in reasons.items()
               if reason in ("awaiting new evidence", "already reserved")}
    legacy_holds = {key for key, reason in reasons.items()
                    if reason in ("held", "restricted operation", "readback only", "human decision")}
    declared = set(jira["holds"])
    archived = binding.get("archived_holds", [])
    require(isinstance(archived, list) and all(isinstance(key, str) for key in archived)
            and len(archived) == len(set(archived))
            and set(archived) <= declared - jira["routes"].keys(), "invalid archived holds")
    require(legacy_holds <= declared, "previous delivery or hold changed")
    guarded = set(guarded) | legacy_holds | declared | set(archived)
    successors = successors or {}
    current, by_key, by_id, incomplete = _issue_ids(
        binding, previous, guarded | waiting, strict=strict, successors=successors,
    )
    enrolled = entries.keys()
    require(enrolled <= current.keys() | by_key.keys() | guarded | waiting,
            "unbound intake route")
    blocked = set()
    for key, ident in current.items():
        old_keys = by_id.get(ident, set())
        if (old_keys - {key} or by_key.get(key, {ident}) != {ident}
                or key in guarded or key in incomplete):
            blocked.add(key)
            continue
        if key in successors:
            continue
        if "intake" not in binding:
            if key in waiting:
                require(key in jira["holds"] or not jira["routes"][key].get("authorized"),
                        "previous trigger remains unavailable")
            elif old_keys:
                blocked.add(key)
            continue
        if not (old_keys or key in waiting or key in enrolled):
            continue
        try:
            require(key in entries and key in waiting,
                    "intake or prior disposition unavailable")
            intake.verify(key, entries[key], binding, previous)
        except (ValueError, OSError, KeyError, TypeError, AttributeError, RecursionError):
            blocked.add(key)
    while True:
        dependent = {key for key, route in jira["routes"].items()
                     if blocked.intersection(route["dependencies"])}
        if dependent <= blocked:
            return blocked
        blocked.update(dependent)


def _apply_intake_holds(outcomes, blocked):
    for key in blocked & outcomes.keys():
        outcomes[key]["held"] = True


class _Preview(delivery._Cycle):
    """Run the engine on private copies. The effect boundary only records intents."""

    def __init__(self, binding, observed_at, rows, db):
        self.project = binding["engine"]["project"]
        self.rows = lambda: rows
        self.operations, self.reservations = {}, {}
        self.started = False
        self.db = db
        self.selector = SimpleNamespace(config=binding["worker"])
        delivery._config(binding["engine"], self)
        report = dict(errors=[], held=[], overdue=[], outcomes={})
        checks = None
        if "adoptions" in binding:
            checks = SimpleNamespace(existing=ExistingChanges(GitHubIntegration(binding["github"]),
                                                             binding["adoptions"]))
        if rows and "stage" in binding:
            from .stage import ProtectedStage
            github = GitHubIntegration(binding["github"])
            stage = ProtectedStage(github, binding["engine"], binding["stage"], lambda _: False,
                                   adoptions=binding.get("adoptions"))
            checks = checks or SimpleNamespace()
            # Reconstruct only settled publication and review history. The
            # comparison must never request a write token or submit a review.
            if "publication" in binding:
                checks.publish = checks.attest = self
            checks.stage = SimpleNamespace(supplement=stage.supplement, supplement_current=stage.supplement_current,
                                           failed_checks=stage.failed_checks, readback=self.readback,
                                           ready=stage.ready)
            checks.integration = github.integration
        if "stage" in binding or "acceptance" in binding:
            checks = checks or SimpleNamespace()
            checks.investigate = _can_investigate(binding)
            checks.test_coverage = _coverage_reader(binding)
            checks.epic_children = epics.groups(binding)
        super().__init__(binding["engine"], self, self, self, checks, observed_at, report)

    def _external(self, item, action, run):
        if action["action"] == "stage" and action["id"] not in self.jobs:
            return super()._external(item, action, run)
        require(action["id"] in self.jobs, "new external operation needs separate comparison")
        return super()._external(item, action, False)

    def reserve(self, job):
        # _Cycle._record keeps freeze and decision entries in the in-memory job map.
        return job["id"] not in self.jobs

    def provision(self, job):
        raise RuntimeError("no shadow delivery")

    retire = provision

    def discover(self, project, repository):
        return []  # No live sessions are admitted to a cutover comparison.

    def available(self, project, repository, phase, exclude):
        if self.started:
            return False
        self.profile = EphemeralWorker._profile(self.selector, self.db, phase, exclude)
        return self.profile is not None

    def _intent(self, job, disposition):
        key, packet = job["outcome"], job["packet"]
        worker = job["worker"]
        if disposition == "reserve" and job["action"] == "provision":
            self.started = True
            worker = self.profile["worker"]
        op = dict(action=job["action"], phase=packet.get("phase"), worker=worker,
                  revision=job["revision"], disposition=disposition)
        self.operations.setdefault(key, []).append(op)
        self.reservations.setdefault(key, []).append(dict(id=job["id"], packet=digest(packet)))

    def readback(self, job):
        self._intent(job, "readback")
        return None

    def _effect(self, job, invoke, *, preflight=None):
        if job["id"] not in self.jobs:
            if job["action"] == "stage":
                if preflight is None or preflight():
                    self._intent(job, "reserve")
                    self._record(job)
                return
            if preflight is not None:
                phase = job["packet"]["phase"]
                checks = self.config.get("repair_failed_checks")
                allowed = (phase in ("review", "investigate") or (phase == "repair" and checks)
                           or (phase == "test" and getattr(self.checks, "stage", None) is not None))
                require(job["action"] == "provision" and allowed and preflight(),
                        "cannot preview an unverified candidate")
            self._intent(job, "reserve")


def _inventory(state, binding):
    previous = _rows(state, state.name)
    keys = {job["outcome"] for job, _ in previous} | set(binding["holds"])
    current = _folder(state, binding)
    if os.path.lexists(current):
        keys.update(job["outcome"] for job, _ in _rows(current, state.name))
    if os.path.lexists(state / "last.json"):
        keys.update(private(state / "last.json"))
    queue = Path(binding["queue"]).resolve(strict=True)
    with closing(sqlite3.connect(queue.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='revisions'").fetchone():
            keys.update(key for key, in db.execute("SELECT item FROM revisions"))
    return keys


def _pending(jobs, excluded, closed=()):
    # Only exact first attempts reconciled by this scan can be left out.
    return {job["outcome"] for job in jobs if job["action"] in delivery._ACTIONS
            and not (job["action"] == "provision" and job["id"] in closed)
            and not (job["action"] == "repair" and job["id"] in excluded)}


def propose(state, binding, observed_at):
    """Compute initial decisions at a fixed observation time. Never export these as predecessor evidence."""
    require(type(observed_at) is int and observed_at >= 0, "invalid observation time")
    blocked, bridges = _verification(state, binding)
    GitHubIntegration(binding["github"])
    require(all(service.file_hash(p["executable"]) == p["sha256"]
                for p in binding["worker"]["profiles"]), "changed worker")
    folder = _folder(state, binding)
    rows = []
    if os.path.lexists(folder):
        _private(folder, stat.S_ISDIR)
        rows = _rows(folder, state.name)
        require(not _live(folder) and all(
            job["packet"]["generation"] == binding["engine"]["generation"] for job, _ in rows
        ), "active or foreign generation requires reconciliation")
    def evidence_snapshot():
        # An unresolved tracker write can short-circuit evaluation before a
        # question is reconstructed. Compare the underlying observations too.
        read = _coverage_reader(binding)
        if read is None:
            return {}
        proofs = {key: [] for key in binding["acceptance"]["requirements"]}
        for work, result in rows:
            key = work["outcome"]
            if (key in proofs and work["action"] in ("test", "assess")
                    and result and result["status"] == "pass"):
                proofs[key].append((work["id"], read(work, result)))
        return proofs

    evidence = evidence_snapshot()
    tracker = DeliveryJira(binding["jira"], predecessors=bridges)
    tracker.epics = binding.get("epics", {})
    page = tracker.read()
    engine = binding["engine"]
    outcomes = delivery._snapshot(page, engine)
    require(set(outcomes) == set(binding["jira"]["routes"]) and page["watermark"] == digest(page["outcomes"]),
            "incomplete observation")
    archived = binding.get("archived_holds", [])
    require(isinstance(archived, list) and len(archived) == len(set(archived))
            and set(archived) <= set(binding["holds"]) - outcomes.keys(), "invalid archived holds")
    items = {}
    for key, item in outcomes.items():
        other, fields, _, _ = tracker._issue(key)
        require(digest(other) == digest(item), "observation changed")
        items[key] = dict(observation=digest(item), status=fields["status"]["id"],
                          owner=tracker.reader._owner(fields), assignee=tracker.reader._account(fields["assignee"]))
    _apply_intake_holds(outcomes, blocked)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE leases(principal, live)")
        preview = _Preview(binding, observed_at, rows, db)
        if engine.get("local_rework") or engine.get("review_setups"):
            # The comparison uses the incumbent mailbox read-only, before
            # profile rotation. Simulated leases cannot prove retirement.
            _private(folder / "leases.sqlite3", stat.S_ISREG)
            mailbox = SimpleNamespace(path=folder / "leases.sqlite3")
            preview.closed_setup = lambda j: EphemeralWorker.closed_setup(mailbox, j)
            preview.closed_ack = lambda j, r: EphemeralWorker.closed_ack(mailbox, j, r)
        preview.run(outcomes)
    require(not preview.report["errors"], "unable to plan delivery")
    for key, item in items.items():
        view = preview.report["outcomes"][key]
        item["decision"] = dict(state=view["state"], owner=view["owner"], candidate=view["candidate"],
                                next_action=view["next_action"], operations=preview.operations.get(key, []))
        if "acceptance" in binding:
            # Reservations are intentionally outside the comparison export.
            # Bind the proof and question even when the next operation is unchanged.
            names = binding["acceptance"]["requirements"].get(key)
            item["decision"]["coverage"] = digest([names, evidence.get(key), view["last_result"], view["question"]])
    for key, epic in epics.groups(binding).items():
        items[key]["decision"]["epic"] = epic
        items[key]["decision"]["plan"] = digest(binding["epics"][epic])
        items[key]["decision"]["result"] = digest(preview.report["outcomes"][key]["last_result"])
    if tracker.epics:
        from .epic_jira import Board
        pending = _pending((j for j, r in rows if not delivery._terminal(r)), preview.excluded_repairs,
                           preview.closed_setups)
        for epic, plan in tracker.epics.items():
            board = Board(tracker, folder / "epic-journal", lambda: False, preview=True)
            initial = board.fields(epic, plan["id"])
            result = "pending"
            if pending.isdisjoint(plan["children"]):
                result = epics.reconcile(board, binding, epic, preview.report["outcomes"], lambda *_: True)
            require(initial == board.fields(epic, plan["id"]), "epic changed during comparison")
            for key in plan["children"]:
                items[key]["decision"]["rollup"] = dict(source=digest(initial), result=result,
                                                        operations=board.operations)
    require((blocked, bridges) == _verification(state, binding), "intake evidence changed during comparison")
    require(rows == (_rows(folder, state.name) if os.path.lexists(folder) else []),
            "delivery journal changed during comparison")
    require(evidence == evidence_snapshot(), "acceptance evidence changed during comparison")
    return dict(project=state.name, repository=engine["repository"], generation=engine["generation"],
                checkpoint=binding["checkpoint"], predecessor=binding["predecessor"],
                observed_at=observed_at, watermark=page["watermark"], items=items,
                archived_holds=sorted(archived), reservations=preview.reservations)


def shadow(state, binding):
    """Compare every prior ticket, including keys dropped from the routing table."""
    _verify(state, binding)
    source = binding.get("comparison")
    require(isinstance(source, dict) and isinstance(source.get("items"), dict)
            and source["items"], "missing predecessor decisions")
    proposed = propose(state, binding, source["observed_at"])
    prior, current = source["items"], proposed["items"]
    archived = set(proposed["archived_holds"])
    required = (_inventory(state, binding) | current.keys() | prior.keys()) - archived
    differences = {}
    for key in sorted(required):
        if key not in current or key not in prior:
            differences[key] = ["missing route" if key not in current else "missing predecessor"]
        elif not isinstance(prior[key], dict) or prior[key].keys() != current[key].keys():
            differences[key] = ["invalid predecessor fields"]
        elif digest(prior[key]) != digest(current[key]):
            differences[key] = [field for field in current[key]
                                if digest(prior[key][field]) != digest(current[key][field])]
    mismatch = [k for k, value in proposed.items() if k not in ("items", "reservations")
                and digest(source.get(k)) != digest(value)]
    if proposed["watermark"] != binding["watermark"]:
        mismatch.append("registry watermark")
    if source.keys() != proposed.keys() - {"reservations"}:
        mismatch.append("invalid predecessor export fields")
    if prior.keys() & archived:
        mismatch.append("archived ticket in active export")
    return dict(project=state.name, binding=digest(binding), package=service.package_id(),
                watermark=proposed["watermark"], proposed=proposed, differences=differences,
                compared=len(required), mismatch=mismatch, matches=not differences and not mismatch)


def _grant(state, binding, registry, document):
    folder = _folder(state, binding)
    _private(folder, stat.S_ISDIR)
    require(private(folder / "manifest.json") == _manifest(binding), "generation changed")
    _verify(state, binding)
    grant = private(folder / "authorization.json")
    engine = binding["engine"]
    expected = {key: engine[key] for key in ("project", "repository", "approval", "generation")}
    expected.update(package=service.package_id(), binding=digest(binding),
                    checkpoint=binding["checkpoint"], predecessor=binding["predecessor"],
                    revision=grant["revision"], decision=grant["decision"], evidence=grant["evidence"])
    require(grant == expected and re.fullmatch("[0-9a-f]{40}", grant["revision"])
            and all(re.fullmatch(_SHA, grant[k]) for k in ("decision", "evidence"))
            and digest(service.checked(binding["interlock"], state.name, engine["generation"]))
            == digest(dict(grant, exclusive=True)), "delivery grant or writer unverified")
    require(not any(os.path.lexists(p / "stop") for p in (state.parent, state, folder))
            and digest(private(registry)) == digest(document)
            and private(folder / "authorization.json") == grant, "writer revoked")
    return grant


class _Checks:
    def __init__(self, binding, ledger, fence):
        self.github = GitHubIntegration(binding["github"])
        self.investigate = _can_investigate(binding)
        self.test_coverage = _coverage_reader(binding)
        self.epic_children = epics.groups(binding)
        self.adoptions = binding.get("adoptions", {})
        self.existing = ExistingChanges(self.github, self.adoptions)
        self.diagnostics = {}
        self.binding, self.ledger, self.fence = binding, ledger, fence

    def integration(self, config, outcome, candidate, review):
        proof = self.github.integration(config, outcome, candidate, review)
        if proof is None:
            self.diagnostics[outcome["id"]] = self.github.last_reason
        return proof

    def authorize(self, config, snapshot):
        require(config == self.binding["engine"]
                and (self.ledger.rows() or snapshot["watermark"] == self.binding["watermark"]),
                "initial comparison changed")
        self.admitted = {item["id"]: item for item in snapshot["outcomes"]}
        return dict(self.fence(), verified=True, writer=True)

    def supplement_current(self, job):
        plan = job["packet"]["review_supplement"]
        pin = self.binding["engine"].get("review_supplements", {}).get(job["outcome"])
        return (pin and delivery._key(plan) == pin and plan["head"] == job["revision"]
                and self.stage.supplement_current(plan))

    def failure_current(self, job):
        """Recheck the durable failure after reservation at the worker boundary."""
        packet = job["packet"]
        # Derive the obligation from ordered durable history. A failed
        # correction appends a verdict but cannot erase the original failure.
        rows = {j["id"]: (j, r) for j, r in self.ledger.rows()}
        required = None
        for prior, result in rows.values():
            if prior["id"] == job["id"]:
                break
            if (prior["outcome"] != job["outcome"] or prior["criterion"] != job["criterion"]
                    or prior["packet"]["generation"] != packet["generation"]
                    or prior["packet"]["input_revision"] != packet["input_revision"]):
                continue
            if prior["action"] == "check-failure":
                required = prior["id"]
            elif prior["action"] == "repair" and result and result["status"] == "pass":
                required = None
        else:
            return False
        if required is None:
            return "failed_check" not in packet
        if packet.get("failed_check") != required or not self.binding["engine"].get("repair_failed_checks"):
            return False
        marker, receipt = rows[required]
        action = marker["packet"]["stage_job"]
        proof = marker["packet"]["proof"]
        reference = "check-failure/" + marker["id"] + "/" + delivery._key(proof)
        return (marker["action"] == "check-failure" and receipt is None
                and all(marker[k] == action[k] == job[k] for k in ("project", "outcome", "criterion"))
                and all(marker["packet"][k] == action["packet"][k] == packet[k]
                        for k in ("generation", "repository", "input_revision"))
                and action["id"] not in rows and packet["references"].count(reference) == 1
                and marker["revision"] == proof["head"] == action["revision"]
                and proof["base"] == job["revision"] and self.stage.failed_checks(action) == proof)

    def gap_current(self, job):
        packet = job["packet"]
        gap = packet["gap"]
        rows = self.ledger.rows()
        prior = [(j, r) for j, r in rows if j["id"] == gap["source"]]
        if len(prior) != 1:
            return False
        source, result = prior[0]
        return (source["action"] in ("assess", "test") and result is not None
                and all(source[k] == job[k] for k in ("project", "outcome", "criterion", "revision"))
                and all(source["packet"][k] == packet[k] for k in
                        ("repository", "generation", "input_revision", "integration"))
                and packet["attempt"] == source["id"]
                and packet["coverage_scope"] == self.test_coverage.scope(source, result)
                and source["packet"]["binding"]["principal"] in packet["exclude"]
                and (source["action"] == "assess" or self.proof_current(source))
                and delivery._same_gap(self, source, result, gap))

    def proof_current(self, job, *, final_fence=lambda: True):
        """Reconstruct from durable receipts, even during split write recovery."""
        packet = job["packet"]
        item = dict(id=job["outcome"], criterion=job["criterion"], revision=packet["input_revision"])
        rows = [(j, r) for j, r in self.ledger.rows() if j["outcome"] == item["id"]
                and j["criterion"] == item["criterion"] and r and r["status"] == "pass"
                and j["packet"]["generation"] == packet["generation"]
                and j["packet"]["input_revision"] == item["revision"]]
        if job["action"] == "project":
            view = packet["intent"]["projection"]
            if view["state"] not in ("acceptance", "accepted", "verified"):
                return final_fence()

            def matches_result(work, result, *, final=False):
                covered, _ = delivery._covered_result(
                    self, work, result, final_fence=final_fence if final else None,
                )
                return covered is not None and covered == view["last_result"]

            if view["candidate"] == item["revision"]:
                # An unchanged baseline needs the original assessment, no merge.
                assessments = [(j, r) for j, r in rows if j["action"] == "assess"
                               and j["revision"] == item["revision"] and matches_result(j, r)]
                return (item["id"] not in self.binding["engine"].get("diagnostics", [])
                        and len(assessments) == 1
                        and not any(j["action"] in ("repair", "review", "test") for j, _ in rows)
                        and any(j["action"] == "retire" and j["packet"]["work"] == assessments[0][0]["id"]
                                and j["packet"]["binding"] == assessments[0][0]["packet"]["binding"]
                                for j, _ in rows)
                        and matches_result(*assessments[0], final=True))
            tests = [(j, r) for j, r in rows if j["action"] == "test"
                     and j["revision"] == view["candidate"] and matches_result(j, r)]
            if len(tests) != 1:
                return False
            packet = tests[0][0]["packet"]
        # A retest is a new reservation for a specific prior test failure.
        # Check the durable original again at dispatch and acceptance.
        if "retest" in packet:
            pin = self.binding["engine"].get("frozen_retests", {}).get(item["id"])
            if (not pin or packet["retest"] != pin or not any(
                    j["action"] == "test" and r and r["status"] == "fail"
                    and j["outcome"] == item["id"] and j["criterion"] == item["criterion"]
                    and digest(j["packet"]["integration"]) == digest(packet["integration"])
                    and j["packet"]["attempt"] + 1 == packet["attempt"]
                    and "retest" not in j["packet"] and r["evidence"] in packet["references"]
                    and delivery._key(j, r) == pin for j, r in self.ledger.rows())):
                return False
        proof = packet["integration"]
        reviews = [r for j, r in rows if j["action"] == "review" and j["revision"] == proof["revision"]
                   and r["native_id"] == proof["review"]]
        if len(reviews) != 1:
            return False
        review = reviews[0]
        if "publication" in self.binding:
            approvals = [r for j, r in rows if j["action"] == "attest" and j["packet"]["review"] == review]
            if len(approvals) != 1:
                return False
            review = dict(review, attested=True, evidence=approvals[0]["evidence"])
        current = self.integration(self.binding["engine"], item, proof["revision"], review)
        # The remote read can outlive an evidence withdrawal. Revalidate just
        # before authorizing a projection, including a recovered split write.
        return digest(current) == digest(proof) and (
            job["action"] != "project" or matches_result(*tests[0], final=True)
        )


class _Workers(EphemeralWorker):
    """Only launch from a newly reserved job under the current grant."""

    def available(self, *args):
        return self.room() and super().available(*args)

    def _before(self, job):
        try:
            require(job["action"] != "provision" or self.room(), "no capacity")
            require(self.permitted(job), "worker authorization revoked")
        except Exception as error:
            if delivery._guarded(job):
                raise delivery.BeforeDispatchDenied() from error
            raise

    def provision(self, job):
        self._before(job)
        self.started = True
        return super().provision(job)

    def send(self, job, packet):
        self._before(job)
        return super().send(job, packet)

    def retire(self, job):
        require(self.permitted(job), "retirement revoked")
        return super().retire(job)


def _scan(registry, document, project, slots):
    binding = document["projects"][project]
    state = registry.parent / project
    with service.ownership(state, "writer.lock"):
        folder = _folder(state, binding)
        grant = _grant(state, binding, registry, document)
        engine = binding["engine"]
        ledger = DeliveryLedger(folder, project, existing=True)
        rows = _rows(folder, project)
        require(all(job["packet"]["generation"] == engine["generation"]
                    and job["packet"]["repository"] == engine["repository"] for job, _ in rows),
                "foreign delivery generation")

        def fence():
            require(_grant(state, binding, registry, document) == grant, "grant changed")
            return grant

        _, bridges = _verification(state, binding)

        def intake_holds():
            held, current = _verification(state, binding)
            return held | {key for key in current.keys() | bridges.keys()
                           if current.get(key) != bridges.get(key)}

        def permitted(job):
            key = job["outcome"]
            if not (job in ledger.pending() and fence() == grant and key not in intake_holds()):
                return False
            if job["action"] == "project":
                # Split writes change the issue. Jira verifies their native history.
                return checks.proof_current(job, final_fence=lambda: fence() == grant)
            if (job["action"] in ("provision", "investigate") and job["packet"]["phase"] == "investigate"
                    and not checks.gap_current(job)):
                return False
            if (job["action"] in ("provision", "test") and job["packet"]["phase"] == "test"
                    and not checks.proof_current(job)):
                return False
            if (job["action"] in ("provision", "repair") and job["packet"]["phase"] == "repair"
                    and not checks.failure_current(job)):
                return False
            if (delivery._guarded(job) and job["packet"]["phase"] == "review"
                    and not checks.supplement_current(job)):
                return False
            # Remote checks can outlive a tracker revision or a new hold.
            item, _, _, valid = tracker._issue(key)
            return (valid and item["authorized"] and not item["held"] and item["dependencies_ready"]
                    and item == checks.admitted.get(key) and key not in intake_holds() and fence() == grant)

        def room():
            if not slots or worker.started:
                return False
            free = document["capacity"]
            for key, other in document["projects"].items():
                try:
                    other_state = registry.parent / key
                    current = _folder(other_state, other)
                    free -= _live(current)
                    for prior in other_state.glob("delivery-*"):
                        if prior != current:
                            _private(prior, stat.S_ISDIR)
                            free -= _live(prior)
                except (OSError, ValueError, sqlite3.Error):
                    # A damaged journal cannot prove its leases are gone.
                    quota = other["engine"]["capacity"]
                    require(type(quota) is int and quota >= 0, "unknown worker capacity")
                    free -= quota
            return free > 0

        worker = _Workers(folder, binding["worker"], existing=True)
        worker.started, worker.permitted, worker.room = False, permitted, room
        def follow_on(job, evidence):
            return (job["action"] == "project" and evidence["id"] == digest(job)
                    and evidence["operation"] in ("transition", "comment")
                    and evidence == tracker.comment_authorization(job) and permitted(job))

        tracker = DeliveryJira(binding["jira"], authorize=permitted, ledger=ledger,
                               authorize_comment=follow_on, predecessors=bridges)
        tracker.epics = binding.get("epics", {})
        checks = _Checks(binding, ledger, fence)
        recovery_errors = 0
        for job in ledger.pending():
            if job["action"] == "project":
                try:
                    tracker.recover_comment(job)
                except Exception:
                    # The original reservation remains unknown until independent readback.
                    recovery_errors += 1
        if "publication" in binding:
            from .publication import Publisher
            from .reviewer import ReviewSubmission
            checks.publish = Publisher(checks.github, engine, binding["publication"], permitted)
            checks.attest = ReviewSubmission(checks.github, engine, binding["review_app"], permitted,
                                       adoptions=checks.adoptions)
        if "stage" in binding:
            from .stage import ProtectedStage
            checks.stage = ProtectedStage(checks.github, engine, binding["stage"], permitted,
                                       adoptions=checks.adoptions)
        def read():
            page = tracker.read()
            blocked = intake_holds()
            for item in page["outcomes"]:
                if item["id"] in blocked:
                    item["held"] = True
            return page

        observed = SimpleNamespace(read=read, apply=tracker.apply, readback=tracker.readback)
        from . import conversation
        try:
            checks.queued = conversation.pending(registry.parent, binding)
        except Exception:
            checks.queued = {}
            recovery_errors += 1
        report = scan_once(engine, ledger, observed, worker, checks, time.time)
        if tracker.epics and hasattr(checks, "admitted"):
            pending = _pending(ledger.pending(), report.get("excluded_repairs", ()), report.get("closed_setups", ()))
            from .epic_jira import Board

            def current(key, view):
                item, _, _, valid = tracker._issue(key)
                initial = checks.admitted[key]
                if not (valid and item["authorized"] and item["dependencies_ready"]
                        and not item["held"] and key not in intake_holds()
                        and item["epic_guard"] == initial["epic_guard"]):
                    return False
                # Reuse the ordinary frozen proof check without dispatching a projection.
                packet = dict(generation=engine["generation"], input_revision=item["revision"],
                              intent=dict(projection=view))
                query = dict(outcome=key, criterion=item["criterion"], action="project", packet=packet)
                return checks.proof_current(query, final_fence=lambda: fence() == grant)

            for epic, plan in tracker.epics.items():
                try:
                    views = report["outcomes"]
                    ready = {k: views[k] for k in plan["children"]
                             if views.get(k, {}).get("state") == "verified"}
                    if plan["children"].keys() <= views.keys() and pending.isdisjoint(plan["children"]):
                        def allowed():
                            return (all(current(k, v) for k, v in ready.items())
                                    and not (set(plan["children"]) & intake_holds()) and fence() == grant)
                        board = Board(tracker, folder / "epic-journal", allowed)
                        checks.diagnostics[epic] = epics.reconcile(board, binding, epic, views, current)
                except (ValueError, KeyError, OSError, TypeError) as exc:
                    checks.diagnostics[epic] = "reconcile epic " + type(exc).__name__
                    recovery_errors += 1
        try:
            conversation.publish(registry.parent, binding, checks.queued, report, checks.diagnostics)
        except Exception:
            recovery_errors += 1
        # Only new workers consume broker slots. Never emit ticket or worker text.
        return dict(project=project, sent=worker.started, watermark=report["watermark"],
                    reservations=len(report["sent"]), reconciled=len(report["reconciled"]),
                    holds=len(report["held"]), errors=len(report["errors"]) + recovery_errors,
                    gates=checks.diagnostics,
                    states={k: v["state"] for k, v in report["outcomes"].items()})


def run(mode, registry):
    registry = Path(registry).absolute()
    document = private(registry)
    projects = document["projects"]
    require(projects and all(re.fullmatch("[A-Z][A-Z0-9]*", key) for key in projects)
            and type(document["capacity"]) is int and document["capacity"] > 0, "invalid registry")
    root = registry.parent
    _private(root, stat.S_ISDIR)
    if mode == "shadow":
        results = {}
        for project, binding in projects.items():
            try:
                results[project] = shadow(root / project, binding)
            except Exception as exc:
                results[project] = {"error": type(exc).__name__}
        print(json.dumps(results, sort_keys=True))
        return int(any(not row.get("matches") for row in results.values()))

    require(mode in ("serve", "once"), "unknown operation")
    with service.ownership(root):
        while True:
            if os.path.lexists(root / "stop"):
                return 0 if mode == "serve" else 1
            require(digest(private(registry)) == digest(document), "changed registry")
            report = run_cycle(root, list(projects),
                               lambda code, slots: _scan(registry, document, code, slots),
                               capacity=document["capacity"], drain=True)
            print(json.dumps(report, sort_keys=True), flush=True)
            if mode == "once":
                return int(bool(report["busy"] or not report["enabled"] or report["errors"]
                                or any(row["errors"] for row in report["reports"].values())))
            time.sleep(30)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["shadow", "once", "serve"])
    parser.add_argument("registry", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    return run(args.mode, args.registry)


if __name__ == "__main__":
    sys.exit(main())
