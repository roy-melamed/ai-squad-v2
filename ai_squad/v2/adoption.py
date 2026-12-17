"""Read back an operator-pinned PR before fresh independent review."""

import re

from .integration import _id, _require, _sha, _time


_FIELDS = {"base", "head", "ref", "number", "author", "principal", "criterion"}


def _ref(value):
    return (isinstance(value, str) and ".." not in value and value != "stage"
            and all(re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", part)
                    and not part.endswith((".", ".lock")) for part in value.split("/")))


def verify(github, route, *, merged=False):
    """Return the canonical PR URL after exact readback. Reject mismatches."""
    try:
        _require(isinstance(route, dict))
        pinned = route.copy()
        url = _verify(github, pinned, merged)
        _require(route == pinned)
        return url
    except (KeyError, TypeError, AttributeError, IndexError) as error:
        raise ValueError("invalid adoption scope or readback") from error


def _verify(github, route, merged):
    p = github.policy
    _require(isinstance(route, dict) and set(route) == _FIELDS and type(merged) is bool)
    base, head = _sha(route["base"]), _sha(route["head"])
    number, author = _id(route["number"]), _id(route["author"])
    _require(p["branch"] == "stage" and base != head and _ref(route["ref"])
             and all(isinstance(route[key], str) and route[key].strip() == route[key]
                     and route[key] and route[key].isprintable() for key in ("principal", "criterion"))
             and route["principal"] in p["reviewers"] and author not in p["reviewers"].values())

    pull = github.root + f"/pulls/{number}"
    url = f'https://github.com/{p["repository"]}/pull/{number}'

    def read_pr():
        row = github.get(pull)
        _require(_id(row["number"]) == number and _id(row["user"]["id"]) == author
                 and row["html_url"] == url and row["draft"] is False
                 and row["merged"] is merged and row["state"] == ("closed" if merged else "open"))
        for side, revision, ref in (("head", head, route["ref"]), ("base", base, "stage")):
            origin = row[side]
            _require(origin["sha"] == revision and origin["ref"] == ref
                     and _id(origin["repo"]["id"]) == p["repository_id"]
                     and origin["repo"]["full_name"] == p["repository"])
        if merged:
            return _sha(row["merge_commit_sha"]), _time(row["merged_at"])
        return base, None

    frozen, merged_at = read_pr()
    source = github.get(github.root + "/git/commits/" + head)
    _require(source["sha"] == head and [parent["sha"] for parent in source["parents"]] == [base])
    if merged:
        _require(frozen not in (base, head))
        commit = github.get(github.root + "/git/commits/" + frozen)
        _require(commit["sha"] == frozen and [parent["sha"] for parent in commit["parents"]] == [base, head]
                 and _sha(source["tree"]["sha"]) == commit["tree"]["sha"])
    _require(read_pr() == (frozen, merged_at))
    _require(github._stage(frozen)[0] >= 1)
    return url
