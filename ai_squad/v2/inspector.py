"""Provision a project-scoped, read-only evidence inspector before sealing a registry."""
from hashlib import sha256
import json
import os
from pathlib import Path


def provision(binding, folder, *, probes=()):
    """Generate a pinned profile. Optional checks are fixed file digests and byte strings."""
    if any("investigate" in p["capabilities"] for p in binding["worker"]["profiles"]):
        return
    engine = binding["engine"]
    worker = engine["coordinator"]
    if worker not in binding["jira"]["roles"] or worker == engine["human"]:
        raise ValueError("unmapped coordinator")
    policy = dict(project=engine["project"], generation=engine["generation"],
                  repository=engine["repository"], probes=probes, acceptance=binding["acceptance"])
    body = Path(__file__).read_text().split("# Standalone process\n", 1)[1]
    raw = ("#!/usr/bin/python3 -ISB\nPOLICY = " + repr(json.loads(json.dumps(policy))) + "\n" + body).encode()
    pin = sha256(raw).hexdigest()
    target = folder / ("inspector-" + pin)
    if not target.exists():
        with target.open("xb") as out:
            os.fchmod(out.fileno(), 0o700)
            out.write(raw)
    if target.resolve() != target or target.read_bytes() != raw:
        raise ValueError("changed inspector")
    binding["worker"]["profiles"].append(dict(worker=worker, principal="independent-evidence-inspector",
                                               capabilities=["investigate"], executable=str(target), sha256=pin))


# Standalone process
import hashlib
import json
from pathlib import Path
import re
import sys


def read_file(path, expected=None):
    if (path.resolve() != path or not path.is_file() or not 0 < path.stat().st_size <= 16777216
            or path.stat().st_mode & 0o077):
        raise ValueError("invalid input")
    raw = path.read_bytes()
    if expected and hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("input changed")
    return raw


def inspect(policy, job):
    """Recheck material observations. Never invoke the test or import project code."""
    gap = job["packet"]["gap"]
    key = job["outcome"]
    names = policy["acceptance"]["requirements"][key]
    root = Path(policy["acceptance"]["directory"])
    scope = job["packet"]["coverage_scope"]
    if not re.fullmatch("[0-9a-f]{64}", scope):
        raise ValueError("scope")
    path = root / (scope + ".json")
    if not path.exists():
        return "missing-record"
    record = json.loads(read_file(path))
    if record["scope"] != scope or not set(record["checks"]) <= set(names):
        raise ValueError("mismatched record")
    for name, entry in record["checks"].items():
        if entry["status"] != "pass" or not re.fullmatch("[0-9a-f]{64}", entry["artifact"]):
            raise ValueError("invalid proof")
        read_file(root / entry["artifact"], entry["artifact"])
    missing = [name for name in names if name not in record["checks"]]
    if missing != gap["missing"] or not missing:
        raise ValueError("changed evidence")
    for probe in policy["probes"]:
        if probe["source"] == gap["source"] and probe["ticket"] == key:
            raw = read_file(Path(probe["file"]), probe["sha256"])
            if all(token.encode() in raw for token in probe["contains"]):
                return "simulation-only"
    return "missing-observation"


def serve(policy):
    first = None
    for line in sys.stdin.buffer:
        request = json.loads(line)
        job, binding = request["job"], request["binding"]
        packet = job["packet"]
        if (policy["project"] != job["project"] or policy["generation"] != packet["generation"]
                or packet["repository"] != policy["repository"] or packet["phase"] != "investigate"
                or binding["principal"] != "independent-evidence-inspector"
                or binding["capabilities"] != ["investigate"]):
            raise ValueError("foreign request")
        reply = dict(job, native_id=request["native_id"], status="pass", evidence="inspector/" + job["id"])
        if first is None:
            if job["action"] != "provision" or binding["principal"] in packet["exclude"]:
                raise ValueError("invalid lease")
            first = binding
            reply.update(binding=binding)
        elif first != binding:
            raise ValueError("changed lease")
        else:
            reply.update(session=binding["session"], lease=binding["lease"])
            if job["action"] == "investigate":
                try:
                    reason = inspect(policy, job)
                except (OSError, KeyError, TypeError, ValueError):
                    reason = "invalid-proof"
                reply.update(evidence=reason + "/" + job["id"])
            elif job["action"] != "retire":
                raise ValueError("invalid action")
        print(json.dumps(reply), flush=True)
        if job["action"] == "retire":
            return


if __name__ == "__main__":
    serve(POLICY)
