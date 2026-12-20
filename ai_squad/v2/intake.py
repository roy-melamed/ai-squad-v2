"""Validate privately enrolled follow-up work against settled assessment receipts."""

from hashlib import sha1, sha256
import os
from pathlib import Path
import re
import stat

from .dispatch import digest
from .interview import specification
from .service import _decode, require


def _bytes(path, *, private=False):
    path = Path(path)
    info = path.lstat()
    require(path.is_absolute() and path.resolve() == path and stat.S_ISREG(info.st_mode)
            and (not private or not info.st_mode & 0o077), "unsafe intake artifact")
    if private:
        require(info.st_uid == os.getuid(), "foreign intake artifact")
    return path.read_bytes()


def _hex(value, size):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{%d}" % size, value) is not None


def _pinned(ref, *, private=False):
    require(set(ref) == {"path", "sha256"} and _hex(ref["sha256"], 64), "invalid intake pin")
    data = _bytes(ref["path"], private=private)
    require(sha256(data).hexdigest() == ref["sha256"], "intake artifact changed")
    return data


def _words(text):
    return re.findall(r"[^\W_]+", text.casefold())


def _sentence(document, text):
    if not isinstance(text, str) or text != text.strip() or not text.endswith((".", "!", "?")):
        return False
    if (not text.isprintable() or not _words(text)
            or re.search(r"[.!?][ \t]+[A-Z]", text)):
        return False
    # A sentence starts at a prose/list boundary or after a sentence terminator.
    start = r"(?m)(?:^[ \t]*(?:(?:[-*+]|[0-9]+[.)])[ \t]+)?|(?<=[.!?])[ \t]+)"
    return re.search(start + re.escape(text) + r"(?=\s|$)", document) is not None


def _material(plan, prior, prd):
    entry = plan["material"]
    kind = entry["kind"]
    if kind == "criterion":
        old_id, new_id = prior["criterion"], plan["criterion"]
        sentence = entry.get("sentence")
        old = prior.get("expected", prior["instruction"])
        old_words = " ".join(_words(old))
        if (set(entry) != {"kind", "sentence"} or sentence != plan["expected"]
                or not all(isinstance(value, str) and value == value.strip()
                           and value.isprintable() and _words(value) for value in (old_id, new_id))
                or _words(old_id) == _words(new_id) or not _sentence(specification(prd), sentence)):
            return False
        # The legacy instruction need not be quoted in the PRD.
        return " " + " ".join(_words(sentence)) + " " not in " " + old_words + " "
    ref = {key: value for key, value in entry.items() if key != "kind"}
    data = _pinned(ref)
    if kind == "content":
        old = prior["pins"].get(ref["path"])
        return _hex(old, 64) and old != ref["sha256"]
    if kind == "revision":
        _, previous = prior["checkout"]
        header = b"commit " + str(len(data)).encode() + b"\0"
        return (_hex(previous, 40) and previous != plan["revision"]
                and re.match(rb"tree [0-9a-f]{40}\n", data) is not None
                and sha1(header + data).hexdigest() == plan["revision"])
    return False


def verify(key, ref, binding, history):
    """Raise on any mismatch. The caller applies the resulting route-local hold."""
    plan = _decode(_pinned(ref, private=True))
    engine, route = binding["engine"], binding["jira"]["routes"][key]
    fields = {"project", "repository", "generation", "approval", "key", "issue", "prior_route",
              "assessment", "assessment_receipt", "report_receipt", "revision", "criterion",
              "expected", "material"}
    require(set(plan) == fields and all(plan[field] == engine[field]
            for field in ("project", "repository", "generation", "approval"))
            and plan["key"] == key and plan["issue"] == route["id"]
            and all(plan[field] == route[field] for field in ("revision", "criterion", "expected")),
            "crossed intake plan")
    prior = plan["prior_route"]
    require(prior["approval"] == binding["prd"] and prior["id"] == route["id"]
            and not prior.get("blocked") and not route.get("blocked")
            and plan["approval"] == binding["prd"]["sha256"]
            and _hex(plan["revision"], 40), "prior issue, hold or approval changed")
    prd = _bytes(binding["prd"]["path"])
    require(sha256(prd).hexdigest() == plan["approval"], "approved PRD bytes changed")

    rows = [(job, result) for job, result in history if job["packet"].get("issue") == plan["issue"]]
    require(rows and all(job["action"] in ("assess", "comment")
                and job["project"] == engine["project"] and job["outcome"] == key
                and result and result["status"] in ("pass", "fail")
                and all(isinstance(result.get(field), str) and result[field].strip()
                        for field in ("native_id", "evidence"))
                and digest({field: result[field] for field in job}) == digest(job)
                for job, result in rows), "unsettled or unverified assessment")
    assessments = [(job, result) for job, result in rows if job["action"] == "assess"]
    reports = {job["packet"]["source"]: (job, result) for job, result in rows
               if job["action"] == "comment"}
    require(assessments and len(rows) == 2 * len(assessments)
            and set(reports) == {job["id"] for job, _ in assessments}, "ambiguous assessment reports")
    for original, result in assessments:
        report, reported = reports[original["id"]]
        verdict = {"pass": "confirmed", "fail": "not confirmed"}[result["status"]]
        text = (f"Evidence check · {original['criterion']} — "
                f"{verdict}. Existing restrictions remain in effect. "
                f"Evidence {digest(result)[:20]} · {original['id'][:20]}")
        require(report == dict(original, id=digest([engine["project"], original["id"], "comment"]),
                               action="comment", packet=dict(text=text, source=original["id"],
                                                             issue=plan["issue"]))
                and reported["status"] == "pass", "wrong assessment report")
    assessment, assessed = assessments[-1]
    _, reported = reports[assessment["id"]]
    packet = assessment["packet"]
    require(assessment["project"] == engine["project"] and assessment["criterion"] == prior["criterion"]
            and assessment["worker"] == prior["worker"] and _hex(assessment["revision"], 64)
            and packet["issue"] == plan["issue"] and packet["operation"] == "assess"
            and packet["instruction"] == prior["instruction"] and packet["binding"] == digest(prior)
            and isinstance(packet["trigger"], str) and packet["trigger"].strip()
            and assessment["id"] == plan["assessment"]
            == digest([engine["project"], plan["issue"], packet["trigger"], "assess"])
            and digest(assessed) == plan["assessment_receipt"], "wrong original assessment")
    require(digest(reported) == plan["report_receipt"], "wrong reporting receipt")
    require(_material(plan, prior, prd), "no verified material change")
