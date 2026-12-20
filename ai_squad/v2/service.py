"""One fair service. Shadow reads the live sources and has no delivery path."""
import argparse
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

from .broker import run_cycle
from .dispatch import cycle, digest
from .comparison import compare, observe
from .handoff import inspect_queue
from .live_ledger import Ledger
from .workers import NativeHarness, _decode


def require(condition, message):
    if not condition:
        raise ValueError(message)


def private(path):
    path = Path(path)
    info = path.lstat()
    require(path.resolve() == path and info.st_uid == os.getuid()
            and stat.S_ISREG(info.st_mode) and not info.st_mode & 0o077,
            "expected a private local document")
    return _decode(path.read_bytes())


def file_hash(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def package_id():
    root = Path(__file__).resolve().parents[1]
    return digest({str(p.relative_to(root)): file_hash(p) for p in root.rglob("*.py")
                   if p.relative_to(root).parts[0] != "_baseline"})


def checked(tool, *args):
    """Only the operator supplies executable pins. Never a ticket or model."""
    script = Path(tool["path"])
    require(script.is_absolute() and script.resolve() == script and
            file_hash(script) == tool["digest"], "changed verifier")
    output = subprocess.check_output([sys.executable, "-IB", str(script), *args],
                                     stderr=subprocess.DEVNULL, timeout=15)
    return _decode(output)


def approval(tool, doc, repository, *, project=None, owner=None):
    if doc.get("kind") == "interview" and project and owner:
        from .interview import check_file
        return check_file(tool, doc, repository, project, owner)
    path = Path(doc["path"])
    meta = _decode(path.with_name("PRD.approval.json").read_bytes())
    require(path.is_absolute() and path.name == "PRD.md" and doc["repository"] == repository
            and meta == doc and file_hash(path) == doc["sha256"]
            and checked(tool, str(path)) == doc["sha256"], "unverified approval")


def valid_routes(binding, tracker):
    """Isolate changed or missing authority to the affected prerequisite closure."""
    policy = binding["policy"]
    checks, good = {}, set()
    for key, route in policy["routes"].items():
        try:
            doc = route["approval"]
            fingerprint = digest(doc)
            if fingerprint not in checks:
                approval(binding["gate"], doc, binding["repository"],
                         project=policy.get("project"), owner=binding.get("jira", {}).get("human"))
                checks[fingerprint] = True
            require(all(file_hash(path) == expected for path, expected in route["pins"].items()),
                    "changed evidence")
            if "checkout" in route:
                root, commit = route["checkout"]
                git = ["git", "--no-optional-locks", "-C", root]
                for cmd, expected in [(["rev-parse", "HEAD"], commit),
                                      (["status", "--porcelain"], "")]:
                    require(subprocess.check_output(git + cmd, text=True, timeout=8,
                                                    stderr=subprocess.DEVNULL).strip() == expected,
                            "changed candidate")
            good.add(key)
        except (ValueError, OSError, KeyError, subprocess.SubprocessError):
            continue
    # Missing active rows aren't evidence that an upstream requirement passed.
    for key, expected in policy["completed"].items():
        if key not in good:
            continue
        try:
            if not tracker.confirm(key, expected):
                good.remove(key)
        except (ValueError, OSError, KeyError):
            good.remove(key)
    ready = set()
    while True:
        step = {k for k in good - ready if set(policy["routes"][k]["requires"]) <= ready}
        if not step:
            return ready
        ready.update(step)


def validate(binding):
    jira, native, policy = binding["jira"], binding["native"], binding["policy"]
    code = policy["project"]
    require(re.fullmatch("[A-Z][A-Z0-9]*", code) and code == jira["project"] == native["project"]
            and native["root"] == jira["root"], "foreign binding")
    remote = subprocess.check_output(["git", "-C", jira["root"], "remote", "get-url", "origin"],
                                     timeout=6, stderr=subprocess.DEVNULL, text=True)
    require(remote.strip().removesuffix(".git") in {
        prefix + binding["repository"] for prefix in ("https://github.com/", "git@github.com:",
                                                       "ssh://git@github.com/")}, "foreign repository")
    approval(binding["gate"], binding["handover"], binding["handover"]["repository"])
    for key, route in policy["routes"].items():
        require(re.fullmatch(code + "-[1-9][0-9]*", key) and
                all(link in policy["routes"] for link in route["requires"] + route["links"]),
                "invalid route")
    return code


def journal(binding):
    checkpoint = inspect_queue(binding["queue"])
    require(checkpoint["project"] == binding["policy"]["project"] and
            checkpoint["unresolved_operations"] == 0 and
            checkpoint["checkpoint"] == binding["checkpoint"], "legacy journal needs reconciliation")
    return checkpoint


def connections(binding, state=None, authorize=None):
    # Only the composition root names concrete adapters.
    from .cloud import CloudJira
    from .herdr import HerdrClient
    client = HerdrClient(binding["native"], authorize=authorize, state=state)
    harness = NativeHarness(binding["policy"]["project"], client, timeout=30)
    return CloudJira(binding["jira"]), client, harness


def shadow(binding):
    project = validate(binding)
    before = journal(binding)
    tracker, _, workers = connections(binding)
    access = tracker.capabilities()
    rows = tracker.snapshot()
    caps = workers.capabilities()
    verified = valid_routes(binding, tracker)
    result = compare(binding["policy"], observe(binding), rows, verified, caps)
    require(before["checkpoint"] == journal(binding)["checkpoint"], "legacy writer advanced during comparison")
    return dict(project=project, watermark=result["watermark"], decisions=result["decisions"],
                matches=result["matches"], paired=result["paired"], worker_actions=caps, access=access, journal=before, verified=sorted(verified),
                proposed=len(result["queue"]), binding=digest(binding), package=package_id())


def admission(binding, state):
    """Check the independently managed cutover gate and writer inhibition every time."""
    project = binding["policy"]["project"]
    grant = private(state / "authorization.json")
    require(not (state.parent / "stop").exists(), "supervisor stopped")
    expected = dict(project=project, revision=grant["revision"], package=package_id(),
                    binding=digest(binding), checkpoint=binding["checkpoint"],
                    decision=grant["decision"], evidence=grant["evidence"])
    require(re.fullmatch("[a-f0-9]{40}", expected["revision"])
            and all(re.fullmatch("[a-f0-9]{64}", expected[i]) for i in ("decision", "evidence"))
            and grant == expected and not (state / "stop").exists(), "invalid grant")
    require(checked(binding["interlock"], project) == dict(grant, exclusive=True),
            "writer ownership not established")
    journal(binding)
    return grant


def _scan(binding, state, capacity):
    project = validate(binding)
    grant = admission(binding, state)
    ledger = Ledger(state, project, existing=True)
    fence = lambda: admission(binding, state) == grant

    def permitted(job):
        return (job in ledger.pending() and fence() and
                job["outcome"] in valid_routes(binding, tracker) and
                tracker.current(job["outcome"]) and fence())

    tracker, client, workers = connections(binding, state, permitted)
    for pending in ledger.pending():
        if pending["action"] == "assess":
            client.bind(pending)
    policy = dict(binding["policy"], consumed=observe(binding)["items"])
    report = cycle(policy, tracker, workers, ledger,
                   lambda _: valid_routes(binding, tracker), fence, capacity=capacity)
    record_changes(state, report)
    return report


def record_changes(state, report):
    """Surface each new finding once. Preserve a durable, body-free status view."""
    path = state / "last.json"
    last = private(path) if path.exists() else {}
    decisions = report["decisions"]
    if last != decisions:
        tmp = path.with_suffix(".new")
        tmp.write_text(json.dumps(decisions, sort_keys=True))
        tmp.chmod(0o600)
        tmp.replace(path)
    report["decisions"] = {k: v for k, v in decisions.items() if last.get(k) != v}


@contextmanager
def ownership(root, name="supervisor.lock"):
    path = Path(root)
    info = path.lstat()
    require(path.resolve() == path and stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.getuid() and not info.st_mode & 0o077, "private root required")
    with (path / name).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def scan(binding, state, capacity):
    with ownership(state, "writer.lock"):
        return _scan(binding, state, capacity)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["shadow", "serve"])
    parser.add_argument("registry", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    registry = args.registry.absolute()
    projects = private(registry)
    require(projects and all(re.fullmatch("[A-Z][A-Z0-9]*", p)
                             and v["policy"]["project"] == p for p, v in projects.items()),
            "invalid registry")
    for field in ("session", "terminal", "pane"):
        identities = [record[field] for config in projects.values()
                      for record in config["native"]["workers"].values()]
        require(len(set(identities)) == len(identities), "worker collision")
    if args.mode == "shadow":
        results = {}
        for project, config in projects.items():
            try:
                results[project] = shadow(config)
            except Exception as exc:
                results[project] = {"error": type(exc).__name__}
        print(json.dumps(results, sort_keys=True))
        return int(any(not report.get("matches") for report in results.values()))
    root = registry.parent
    with ownership(root):
        while not (root / "stop").exists():
            require(private(registry) == projects, "registry changed")
            report = run_cycle(root, list(projects),
                               lambda key, slots: scan(projects[key], root / key, slots), drain=True)
            print(json.dumps(dict(time=int(time.time()), **report)), flush=True)
            time.sleep(30)
    return 0


if __name__ == "__main__":
    sys.exit(main())
