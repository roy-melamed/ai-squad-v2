"""Opt-in replacement supervisor. Shadow compares without delivery or initialization."""
import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time

from . import service
from .broker import run_cycle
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


def initialize(state, binding):
    """Offline helper under both operator locks. Never called on startup or restart."""
    folder = _folder(state, binding)
    folder.mkdir(mode=0o700)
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


def history(state, binding):
    """Preserve earlier holds and decisions even across changes in route membership."""
    current = _folder(state, binding)
    records, holds = {}, set()
    for folder in state.glob("delivery-*"):
        if folder == current:
            continue
        _private(folder, stat.S_ISDIR)
        manifest = private(folder / "manifest.json")
        require(folder.name == "delivery-" + manifest["generation"]
                and manifest["project"] == state.name and not _live(folder),
                "unsettled or foreign generation")
        rows = _rows(folder, state.name)
        holds.update(manifest["holds"])
        # An earlier question, decision or attempted delivery is not a new trigger.
        holds.update(job["outcome"] for job, _ in rows if job["action"] not in ("freeze", "input"))
        records[folder.name] = digest([manifest, rows])
    return digest(records) if records else None, holds


def _verify(state, binding):
    engine, jira = binding["engine"], binding["jira"]
    project = state.name
    require(all(adapter[key] == engine[key]
                for adapter in (jira, binding["github"], binding["worker"])
                for key in ("project", "repository", "generation"))
            and engine["project"] == project and engine["human"] == jira["human"]
            and engine["approval"] == binding["prd"]["sha256"]
            and engine["capacity"] == binding["worker"]["capacity"]
            and set(binding["holds"]) == set(jira["holds"]), "crossed delivery binding")
    for key in ("prd", "handover"):
        doc = binding[key]
        service.approval(binding["gate"], doc, engine["repository"] if key == "prd" else doc["repository"])
    queue = inspect_queue(binding["queue"])
    require(queue["project"] == project and not queue["unresolved_operations"]
            and queue["checkpoint"] == binding["checkpoint"], "legacy checkpoint changed")
    previous = _rows(state, project)
    prior, holds = history(state, binding)
    holds.update(queue["pending_items"])
    holds.update(job["outcome"] for job, receipt in previous
                 if not receipt or receipt["status"] not in ("pass", "fail"))
    if os.path.lexists(state / "last.json"):
        holds.update(key for key, reason in private(state / "last.json").items()
                     if reason in ("held", "restricted operation", "readback only", "human decision"))
    require(digest(previous) == binding["predecessor"] and prior == binding.get("history")
            and holds <= set(jira["holds"]), "previous delivery or hold changed")


def shadow(state, binding):
    """No writer locks, authorizations, worker sessions, posts or new journals."""
    _verify(state, binding)
    GitHubIntegration(binding["github"])
    profiles = binding["worker"]["profiles"]
    require(all(service.file_hash(p["executable"]) == p["sha256"] for p in profiles),
            "changed worker")
    page = DeliveryJira(binding["jira"]).read()
    _verify(state, binding)
    decisions = {}
    for item in page["outcomes"]:
        held = item["held"] or not item["authorized"] or not item["dependencies_ready"]
        decisions[item["id"]] = "held" if held else "decision" if item["question"] else "assess"
    expected = binding.get("comparison", {})
    differences = {key: [expected.get(key), decisions.get(key)] for key in expected.keys() | decisions.keys()
                   if key in expected and expected[key] != decisions.get(key)}
    if "comparison" in binding:
        differences.update({key: [None, decisions[key]] for key in decisions.keys() - expected.keys()})
    return dict(project=state.name, binding=digest(binding), package=service.package_id(),
                watermark=page["watermark"], decisions=decisions, differences=differences,
                matches=page["complete"] is True and page["watermark"] == binding["watermark"]
                and not differences)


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
        return dict(self.fence(), verified=True, writer=True)


class _Workers(EphemeralWorker):
    """Only launch from a newly reserved job under the current grant."""

    def available(self, *args):
        return self.room() and super().available(*args)

    def provision(self, job):
        require(self.room() and self.permitted(job), "provision revoked")
        self.started = True
        return super().provision(job)

    def send(self, job, packet):
        require(self.permitted(job), "send revoked")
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

        def permitted(job):
            return job in ledger.pending() and fence() == grant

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
        tracker = DeliveryJira(binding["jira"], authorize=permitted)
        checks = _Checks(binding, ledger, fence)
        report = scan_once(engine, ledger, tracker, worker, checks, time.time)
        # Only new workers consume broker slots. Never emit ticket or worker text.
        return dict(project=project, sent=worker.started, watermark=report["watermark"],
                    reservations=len(report["sent"]), reconciled=len(report["reconciled"]),
                    holds=len(report["held"]), errors=len(report["errors"]), gates=checks.diagnostics,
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
