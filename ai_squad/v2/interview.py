"""Resolve the specification from verified Grill Me answers, without a document vote."""
from hashlib import sha256
import json
from pathlib import Path

from .dispatch import digest


def _text(value):
    return isinstance(value, str) and value.strip() and value.strip() == value


def validate(brief, *, repository, project, owner, verify):
    """verify must authenticate the complete exchange in the original channel.

    It returns the hash of the exact brief after checking actor, prompts, answers,
    resolution of all material questions and the derived criteria. No default yes.
    """
    if (not all(_text(s) for s in (repository, project, owner))
            or not isinstance(brief, dict) or brief.get("schema") != "grill-me/1"
            or (brief.get("repository"), brief.get("project"), brief.get("owner")) !=
               (repository, project, owner)
            or brief.get("open") != [] or not _text(brief.get("specification"))
            or not isinstance(brief.get("rounds"), list) or not brief["rounds"]):
        raise ValueError("incomplete interview")
    seen = set()
    for turn in brief["rounds"]:
        if (not isinstance(turn, dict) or turn.get("author") != owner or not _text(turn.get("source"))
                or turn["source"] in seen or not _text(turn.get("answer"))
                or not isinstance(turn.get("questions"), list) or not turn["questions"]
                or not all(_text(q) for q in turn["questions"])):
            raise ValueError("missing or repeated interview answer")
        seen.add(turn["source"])
    fingerprint = digest(brief)
    if verify(brief) != fingerprint or fingerprint != digest(brief):
        raise ValueError("unverified conversation")
    return fingerprint


def check_file(tool, doc, repository, project, owner):
    from .service import checked, private, require
    path = Path(doc["path"])
    require(path.is_absolute() and doc["repository"] == repository and project and owner,
            "missing interview identity")
    require(sha256(path.read_bytes()).hexdigest() == doc["sha256"], "changed interview")
    brief = private(path)

    def verify(value):
        if "interviews" not in tool:
            return checked(tool, "--interview", str(path))
        # The original channel adapter, never a worker or an issue, owns this
        # private export directory. A policy pin alone cannot invent answers.
        root = Path(tool["interviews"])
        info = root.lstat()
        require(root.resolve() == root and root.is_dir() and info.st_uid == path.stat().st_uid
                and not info.st_mode & 0o077 and not path.is_relative_to(root),
                "invalid conversation archive")
        refs = [r["source"] for r in value["rounds"]]
        key = digest([repository, project, owner, refs])
        source = private(root / (key + ".json"))
        require(source["project"] == project and source["repository"] == repository
                and source["owner"] == owner and source["rounds"] == value["rounds"]
                and source["resolved"] is True and source["revoked"] is False,
                "original answers unavailable")
        return source["brief"]

    validate(brief, repository=repository, project=project, owner=owner, verify=verify)
    require(brief == private(path) and sha256(path.read_bytes()).hexdigest() == doc["sha256"],
            "changed interview")


def specification(raw):
    """Read internal criteria from either a new interview or an archived document."""
    text = raw.decode()
    if text.lstrip().startswith("{"):
        brief = json.loads(text)
        if isinstance(brief, dict) and brief.get("schema") == "grill-me/1":
            return brief["specification"]
    return text
