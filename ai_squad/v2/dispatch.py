"""Decide which open question can be checked, then reconcile its two effects.

There is no approval inference here. A tracker event can request a bounded
assessment of an existing criterion. It cannot authorize any further work.
"""
from hashlib import sha256
import json


def digest(obj):
    return sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"),
                             allow_nan=False).encode()).hexdigest()


def _trigger(row, route):
    """Only a new, direct and unedited owner comment or bound question qualifies."""
    history = row["comments"]
    if not history:
        return None
    latest = history[-1]
    if (latest["id"] in route["prior"] or latest["created"] != latest["updated"]
            or not latest["text"].strip()):
        return None
    fresh = [c for c in history if c["id"] not in route["prior"] and c["author"] == "human"]
    if fresh:
        if (fresh == [latest] and latest["text"] == route.get("request")
                and sum(c["text"] == latest["text"] for c in history) == 1):
            return latest["id"]
        return None
    question = route.get("question")
    if (latest["author"] == "agents" and question and latest["text"] == question
            and sum(c["text"] == question for c in history) == 1):
        return latest["id"]
    return None


def _disposition(key, row, policy, routes, verified, rows):
    if row["unknown"]:
        return "unmapped status"
    if key in policy["holds"]:
        return "held"
    if row["status_id"] in policy["human"] or row["assignee"] == "human":
        return "human decision"
    if row["assignee"] != "agents" or row["owner"] in ("human", "unknown"):
        return "unverified owner"
    route = routes.get(key)
    if not route or key not in verified or route["id"] != row["id"]:
        return "unverified route"
    if set(row["dependencies"]) != set(route["links"]):
        return "changed dependencies"
    todo = list(route["requires"]) + row["dependencies"]
    seen = set()
    while todo:
        dep = todo.pop()
        if (dep in rows or dep not in verified or dep in policy["holds"]
                or dep not in policy["completed"] or dep not in routes
                or policy["completed"][dep][0] != routes[dep]["id"]):
            return "dependent"
        if dep not in seen:
            seen.add(dep)
            todo.extend(routes[dep]["requires"] + routes[dep]["links"])
    if route.get("blocked"):
        return "restricted operation"
    if (row["owner"] != route["worker"] or row["status_id"] not in route["stages"]):
        return "changed assignment"
    return "eligible" if _trigger(row, route) else "awaiting new evidence"


def plan(policy, rows, verified, capabilities, history):
    """Pure. Only supplied identities and current evidence participate in selection."""
    project, routes = policy["project"], policy["routes"]
    occupied, unresolved, refused, finished, ids = set(), set(), set(), {}, set()
    # Import exactly the same operation IDs we would reserve today. Any drift
    # in presentation, labels or update time is irrelevant to delivery identity.
    for key, item in policy.get("consumed", {}).items():
        if item["receipts"]:
            if not item.get("triggers") or item.get("issue") != routes[key]["id"]:
                unresolved.add(key)
            else:
                ids.update(digest([project, item["issue"], trigger, "assess"])
                           for trigger in item["triggers"])
    for job, receipt in history:
        if job["project"] != project:
            raise ValueError("foreign journal")
        ids.add(job["id"])
        if job["action"] == "consumed":
            continue
        key = job["outcome"]
        if not receipt or receipt["status"] == "received":
            unresolved.add(key)
            if job["action"] == "assess":
                occupied.add(job["worker"])
        elif job["action"] == "assess":
            finished[key] = job, receipt
            if receipt["status"] == "refused":
                refused.add(key)
    decisions, queue = {}, []
    for key, row in sorted(rows.items()):
        reason = _disposition(key, row, policy, routes, verified - ((unresolved | refused) - {key}), rows)
        if key in unresolved:
            reason = "readback only"
        if reason == "eligible":
            route = routes[key]
            identity = [project, row["id"], _trigger(row, route), "assess"]
            op = digest(identity)
            if op in ids:
                reason = "already reserved"
            elif key in refused:
                reason = "held"
            elif (row["owner"] in occupied or
                  "assess" not in capabilities.get(row["owner"], ())):
                reason = "worker unavailable"
            else:
                packet = {"issue": row["id"], "operation": "assess", "instruction": route["instruction"],
                          "trigger": identity[2], "binding": digest(route)}
                queue.append(dict(id=op, project=project, outcome=key, criterion=route["criterion"],
                                  revision=digest(row), worker=row["owner"], action="assess",
                                  packet=packet))
        if reason == "already reserved" and key in finished:
            job, receipt = finished[key]
            post = digest([project, job["id"], "comment"])
            if job["revision"] != digest(row) or job["packet"]["binding"] != digest(routes[key]):
                reason = "result needs reconciliation"
            elif post not in ids:
                # No worker transcript or untrusted issue text crosses into the tracker.
                verdict = {"pass": "confirmed", "fail": "not confirmed", "refused": "blocked"}
                text = (f"Evidence check · {job['criterion']} — "
                        f"{verdict[receipt['status']]}. Existing restrictions remain in effect. "
                        f"Evidence {digest(receipt)[:20]} · {job['id'][:20]}")
                queue.append(dict(job, id=post, action="comment",
                                  packet=dict(text=text, source=job["id"], issue=row["id"])))
                reason = "report evidence"
        if key in refused and reason not in ("report evidence", "readback only"):
            reason = "held"
        decisions[key] = reason
    queue.sort(key=lambda job: (job["action"] != "comment", job["id"]))
    return dict(project=project, watermark=digest(rows), decisions=decisions, queue=queue)


def _comment_result(job, row):
    if row["id"] != job["packet"]["issue"]:
        return None
    matches = [c for c in row["comments"] if c["text"] == job["packet"]["text"]]
    if len(matches) != 1:
        return None
    c = matches[0]
    if c["author"] != "agents" or c["created"] != c["updated"]:
        return None
    return dict(job, status="pass", native_id=c["id"], evidence=digest(c))


def cycle(policy, tracker, workers, ledger, verify, fence, *, capacity=1):
    """Recover first. An admitted job always crosses into readback-only state."""
    if type(capacity) is not int or capacity < 0:
        raise ValueError("invalid capacity")
    rows = tracker.snapshot()
    project = policy["project"]
    report = dict(project=project, sent=[], observed=[], pending=[])
    for job in ledger.pending():
        key = job["outcome"]
        if job["action"] == "comment":
            receipt = _comment_result(job, rows[key]) if key in rows else None
        else:
            receipt = workers.readback(job)
        if receipt:
            if not ledger.observe(job, receipt):
                raise ValueError("conflicting readback")
            report["observed"].append(job["id"])
    report["pending"] = [j["id"] for j in ledger.pending()]

    def decide(snapshot):
        return plan(policy, snapshot, verify(snapshot), workers.capabilities(), ledger.rows())

    proposal = decide(rows)
    report.update({k: v for k, v in proposal.items() if k != "queue"})
    if not proposal["queue"] or not capacity:
        return report
    job = proposal["queue"][0]
    # Everything used for selection is re-read after observing previous results.
    if (not fence() or job not in decide(tracker.snapshot())["queue"]
            or not fence() or not ledger.reserve(job)):
        return report
    report["sent"].append(job["id"])
    if not fence():
        raise RuntimeError("writer changed after reservation")
    if job["action"] == "comment":
        tracker.comment(job["outcome"], job["packet"]["text"])
        latest = tracker.snapshot()
        receipt = _comment_result(job, latest[job["outcome"]]) if job["outcome"] in latest else None
    else:
        receipt = workers.send(job, job["packet"])
    if receipt and not ledger.observe(job, receipt):
        raise ValueError("unverified receipt")
    report["pending"] = [j["id"] for j in ledger.pending()]
    return report
