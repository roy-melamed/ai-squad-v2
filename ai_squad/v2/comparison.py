"""Read-only bridge between a verified incumbent export and live planning.

An export normalizes tracker/receipt revisions and reason codes for comparison.
No previous receipt becomes a new approval, result or authorization.
"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from .dispatch import digest, plan


def require(ok):
    if not ok:
        raise ValueError("unreconciled predecessor input")


def observe(binding):
    """Cross-check the independent export against the actual settled journal."""
    source = binding["predecessor"]
    policy = binding["policy"]
    project = policy["project"]
    require(source["project"] == project and source["checkpoint"] == binding["checkpoint"])
    path = Path(binding["queue"]).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        identity = json.loads(db.execute("SELECT value FROM metadata WHERE key='project'").fetchone()[0])
        require(identity["project"] == project and identity["repository"] == binding["repository"]
                and identity["root"] == binding["jira"]["root"]
                and identity["site"].removeprefix("https://") == binding["jira"]["site"])
        revisions = dict(db.execute("SELECT item,revision FROM revisions"))
        require(set(revisions) <= source["items"].keys())
        receipts = {}
        for op, state, value, ack, end in db.execute("SELECT id,state,body,receipt,result FROM operations"):
            require(state == "settled" and ack and end)
            job, first, last = map(json.loads, (value, ack, end))
            action, target = job["operation"], job["target"]
            key = action["issue"]["item"]
            require(job["id"] == op and action["issue"]["project"] == target["project"] == identity
                    and first["native_id"] == last["native_id"] and first["native_id"]
                    and all(r["target"] == target and r["reservation"] == op and r["evidence"]
                            for r in (first, last)))
            # A housekeeping edit may have advanced the last revision before
            # export. Keep every receipt or block on a missing migration record.
            require(key in source["items"] and action["revision"])
            receipts.setdefault(key, {})[op] = dict(action=action["action"], target=target["role"],
                                                    revision=action["revision"], receipt=digest(last))
    for key, observed in source["items"].items():
        require(observed["legacy_revision"] == revisions.get(key)
                and observed["receipts"] == receipts.get(key, {}))
        if key not in revisions:
            require(key in policy["holds"] and observed["reason"] == "held")
    return source


def compare(policy, source, rows, verified, caps):
    """Compare the same inputs. A changed revision requires a new observation."""
    project = policy["project"]
    require(source["project"] == project and source["watermark"] == digest(rows)
            and set(rows) == set(source["items"]))
    # Import only reservation tombstones. Never ask the new transport to replay
    # or settle a predecessor operation, even when the worker adapter changed.
    history = []
    for key, prior in source["items"].items():
        require(prior["revision"] == digest(rows[key]) and prior["explanation"])
        if prior["receipts"]:
            require(prior.get("triggers") and prior.get("issue") == rows[key]["id"] and
                    prior.get("triggers") == [c["id"] for c in rows[key]["comments"]])
        for op in prior["receipts"]:
            history.append((dict(id=op, project=project, outcome=key, action="consumed",
                                 revision=prior["revision"]),
                            {"status": "settled"}))
    result = plan(dict(policy, consumed=source["items"]), rows, verified, caps, history)
    queue = {job["outcome"]: job for job in result["queue"]}
    comparisons = {}
    for key, reason in result["decisions"].items():
        prior = source["items"][key]
        job = queue.get(key, {})
        observed = {k: prior[k] for k in ("action", "target", "revision", "reason")}
        proposed = dict(action=job.get("action"), target=job.get("worker"),
                        revision=job.get("revision", digest(rows[key])), reason=reason)
        comparisons[key] = dict(previous=observed, proposed=proposed, matches=observed == proposed,
                                explanation=prior["explanation"], legacy_revision=prior["legacy_revision"],
                                receipts=prior["receipts"])
    return dict(result, paired=comparisons, matches=all(x["matches"] for x in comparisons.values()))
