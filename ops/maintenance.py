"""Operator-side maintenance policy. No network, credentials or implicit grants.

The host authenticates the enrollment and independent receipts outside the
candidate package. Never take either from the project, a ticket or the worker.
"""
from copy import deepcopy
from hashlib import sha256
import json
import re


def require(ok):
    if not ok:
        raise ValueError("maintenance authority not verified")


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                             allow_nan=False).encode()).hexdigest()


def pin(value, size=64):
    require(isinstance(value, str) and re.fullmatch("[0-9a-f]{%d}" % size, value))
    return value


def project_record(registry, key):
    """Keep membership and total capacity protected without coupling project data."""
    require(set(registry) == {"projects", "capacity"})
    require(type(registry["capacity"]) is int and registry["capacity"] > 0)
    binding = registry["projects"][key]
    require(binding["engine"]["project"] == key)
    return dict(project=key, members=sorted(registry["projects"]),
                capacity=registry["capacity"], binding=binding)


def scope(registry, key):
    """Default deny. Separate the limited fields that need fresh technical review.

    Every byte, including these variable fields, is still bound in the grant.
    New capabilities, principals, destinations, limits, tickets and connections
    require a separate owner decision. Paths to executable adapters stay fixed.
    """
    record = deepcopy(project_record(registry, key))
    b = record["binding"]
    for field in ("watermark", "comparison", "history"):
        del b[field]
    generation = pin(b["engine"]["generation"])
    for section in ("engine", "jira", "worker", "github"):
        require(b[section].pop("generation") == generation)
    for profile in b["worker"]["profiles"]:
        pin(profile.pop("sha256"))
    pin(b["github"].pop("reader_sha256"))
    pin(b["publication"]["scanner"].pop("sha256"))
    for ticket, route in b["jira"]["routes"].items():
        revision = pin(route.pop("revision"), 40)
        for section in ("stage", "publication"):
            if ticket in b[section]["routes"]:
                require(b[section]["routes"][ticket].pop("base") == revision)
    for proof in b.get("successors", {}).values():
        pin(proof.pop("sha256"))
    return digest(record)


def subject(registry, key, release, evidence, previous, journal, manifest):
    """Exact input to independent review, recomputed by the installed verifier."""
    record = project_record(registry, key)
    require(set(release) == {"revision", "package"})
    return dict(project=key, scope=scope(registry, key), record=digest(record),
                predecessor=pin(previous), journal=pin(journal), manifest=pin(manifest),
                revision=pin(release["revision"], 40), package=pin(release["package"]),
                evidence=pin(evidence))


CHECKS = frozenset(("independent_review", "protected_integration", "ci",
                    "comparison", "history_and_holds", "isolation", "rollback"))


def authorize(registry, key, enrollment, candidate, receipt):
    """Derive a distinct machine grant from authenticated, current inputs only.

    The caller rechecks the previous grant and journal under exclusive locks
    before committing. A receipt is *not* self-authenticating.
    """
    require(enrollment["enabled"] is True and enrollment["project"] == key)
    require(scope(registry, key) == enrollment["scope"] == candidate["scope"])
    require(candidate["project"] == key and candidate["record"] == digest(project_record(registry, key)))
    require(receipt["subject"] == digest(candidate))
    require(receipt["author"] and receipt["reviewer"] and receipt["reviewer"] != receipt["author"])
    require(set(receipt["checks"]) == CHECKS and all(v is True for v in receipt["checks"].values()))
    b = registry["projects"][key]
    engine = b["engine"]
    decision = digest(dict(enrollment=digest(enrollment), subject=digest(candidate),
                           receipt=digest(receipt)))
    return dict(project=key, repository=engine["repository"], generation=engine["generation"],
                approval=pin(engine["approval"]), binding=digest(b),
                checkpoint=pin(b["checkpoint"]), predecessor=pin(b["predecessor"]),
                revision=pin(candidate["revision"], 40), package=pin(candidate["package"]),
                decision=decision, evidence=pin(candidate["evidence"]))


def issue(registry, key, enrollment, release, evidence, previous, journal, manifest,
          authenticate):
    """Host callback validates owner, independent proof and current release pins."""
    candidate = subject(registry, key, release, evidence, previous, journal, manifest)
    receipt = authenticate(deepcopy(enrollment), deepcopy(candidate))
    return authorize(registry, key, enrollment, candidate, receipt)
