"""Project-neutral grouping and concrete, bounded Jira evidence."""
from hashlib import sha256
import json
from pathlib import Path
import re
import stat

from .dispatch import digest
from .service import private, require


def groups(binding):
    """Enrol every active outcome once, never assign a held route by inference."""
    config = binding.get("epics")
    if config is None:
        require(binding.get("prd", {}).get("kind") != "interview", "missing epic plan")
        return {}
    jira = binding["jira"]
    expected = set(binding["acceptance"]["requirements"])
    require(config and expected, "empty epic plan")
    mapping = {}
    for epic, plan in config.items():
        require(re.fullmatch(re.escape(jira["project"]) + r"-[1-9]\d*", epic)
                and epic not in jira["routes"] and plan["id"].isdigit()
                and plan["type"].isdigit() and plan["children"]
                and plan["agent_role"] == jira["roles"][binding["engine"]["coordinator"]]
                and plan["agent_role"] != jira["roles"][jira["human"]]
                and plan["complete"] in jira["excluded"]
                and plan["complete"] not in jira["human_only"], "unsafe epic mapping")
        for key, kind in plan["children"].items():
            require(key in expected and key not in mapping
                    and kind in ("api", "ui", "both", "internal"), "invalid epic child")
            mapping[key] = epic
    require(set(mapping) == expected, "incomplete epic membership")
    return mapping


def api_line(sample):
    """Only sanitized examples from a trusted capture adapter can be published."""
    require(set(sample) == {"method", "path", "payload", "status", "result"}
            and sample["method"] in {"GET", "POST", "PUT", "PATCH", "DELETE"}
            and re.fullmatch(r"/[a-zA-Z0-9_.~/-]{0,95}", sample["path"])
            and type(sample["status"]) is int and 100 <= sample["status"] < 600
            and sample["result"] is not None, "invalid API example")

    def compact(data):
        return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    line = (f'{sample["method"]} {sample["path"]} {compact(sample["payload"])}'
            f' → {sample["status"]} {compact(sample["result"])}')
    require(len(line) <= 360 and line.isprintable() and not re.search(
        r'(?i)bearer|authorization|cookie|token|password|secret|api[-_ ]?key|sk-|@', line),
        "unsafe or lengthy example")
    return line


def capture(root, engine, key, kind, view):
    """A trusted verifier writes sanitized examples beside the technical proofs."""
    scope = digest([engine["project"], engine["repository"], engine["generation"],
                    engine["approval"], key, view["candidate"], view["last_result"], kind])
    example = private(root / (scope + ".example.json"))
    require(example["scope"] == scope and example["redacted"] is True
            and example["mode"] in ("live", "offline", "simulated"), "unbound capture")
    parts = [key, example["mode"]]
    if kind in ("api", "both"):
        parts.append(api_line(example["api"]))
    image = None
    if kind in ("ui", "both"):
        checksum = example["png"]
        require(example["source"] == "browser" and re.fullmatch("[0-9a-f]{64}", checksum),
                "browser screenshot required")
        path = root / checksum
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and path.resolve() == path and not info.st_mode & 0o077
                and info.st_uid == root.stat().st_uid and 0 < info.st_size <= 8_000_000, "unsafe capture")
        image = path.read_bytes()
        require(sha256(image).hexdigest() == checksum and image.startswith(b"\x89PNG\r\n\x1a\n")
                and image.endswith(b"IEND\xaeB\x60\x82"), "invalid screenshot")
    return parts, image


def reconcile(board, binding, epic, views, current):
    """Commit child verification first. Only a complete epic can enter human review."""
    plan, jira = binding["epics"][epic], binding["jira"]
    agent = jira["roles"][binding["engine"]["coordinator"]]
    progress, review = (jira["states"][name] for name in ("investigation", "acceptance"))
    children, eid = plan["children"], plan["id"]
    fields = board.fields(epic, eid)
    require(fields["issuetype"]["id"] == plan["type"] and fields["issuetype"]["hierarchyLevel"] == 1,
            "expected epic")
    status = fields["status"]["id"]
    internal = set(children.values()) == {"internal"}
    terminal = plan["complete"] if internal else review
    require(status in (progress, terminal), "epic outside delivery")
    require(board.members(epic) == {k: jira["routes"][k]["id"] for k in children},
            "epic children changed")
    verified = {k: views[k] for k in children if views.get(k, {}).get("state") == "verified"}
    latest = board.latest(epic)
    expected = {k: [v["candidate"], v["last_result"]] for k, v in verified.items()}
    known = latest or plan.get("imported")
    cycle = board.cycle(epic, eid, fields, agent, known)
    if status == review:
        require(known and known["description"] == digest(fields["description"]), "unknown review")
        if known["proofs"] != expected:
            # Withdraw only our own still-open request. Never edit human terminal states.
            board.version = digest(["withdraw", cycle, known["token"]])
            board.move(epic, eid, target=progress, role=agent, allowed={review})
            return "withdrawn"
    board.version = digest([epic, eid, expected, cycle])
    if status == terminal:
        require(len(verified) == len(children), "stale internal completion")
        board.confirm_owner(fields, agent if internal else jira["roles"][jira["human"]])
    imported = plan.get("imported") if status == review and not latest else None
    lines, proofs = [], {}
    for key, view in sorted(verified.items()):
        require(current(key, view), "child proof changed")
        identity = jira["routes"][key]["id"]
        child = board.fields(key, identity)
        require(child["parent"]["key"] == epic, "changed epic membership")
        if status == progress:
            board.move(key, identity, target=plan["complete"], role=board.technical_owner(child),
                       allowed={*jira["active"], plan["complete"]} - set(jira["human_only"]), parent=epic)
        else:
            require(child["status"]["id"] == plan["complete"], "child reopened")
            board.technical_owner(child)
        proofs[key] = [view["candidate"], view["last_result"]]
        kind = children[key]
        if kind != "internal":
            parts, image = capture(Path(binding["acceptance"]["directory"]), binding["engine"],
                                   key, kind, view)
            if image:
                parts.append(board.attach(epic, eid, image, existing=status == terminal))
            lines.append(" · ".join(parts))
    if len(verified) != len(children):
        return "incomplete"
    require(board.members(epic) == {k: jira["routes"][k]["id"] for k in children},
            "changed epic membership")
    require(all(current(k, v) for k, v in verified.items()), "changed epic proof")
    token = digest([epic, eid, proofs, lines])
    if imported:
        # Read back a bound pre-existing review. Never treat it as acceptance.
        require(imported["token"] == token, "prior review changed")
        return "review"
    description = None
    if lines:
        previous = latest["description"] if latest else plan.get("previous_description")
        description = board.evidence(epic, eid, lines, previous=previous, existing=status == terminal)
    board.record(epic, token, proofs, status == terminal, description)
    if status == progress:
        board.move(epic, eid, target=review if lines else plan["complete"],
                   role=jira["roles"][jira["human"]] if lines else agent, allowed={progress})
    return "review" if lines else "internal"
