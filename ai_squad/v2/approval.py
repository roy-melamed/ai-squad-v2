"""Bind a verified original decision and an independent record to one presentation."""

import re
from .learning import fingerprint


def approval(document, presentation, decision, record, *, owner, recorder):
    """The caller must verify chat provenance and affirmative meaning in context.

    Only synthetic decisions are accepted in this pilot. A fixture cannot authorize live work.
    """
    digest = fingerprint(document)
    expected = {"project": document["project"], "review": presentation["review"], "revision": digest}
    if (document.get("fixture") is not True or not owner or not recorder or owner == recorder
            or not presentation["review"] or not presentation.get("link")
            or not all(all(row.get(k) == v for k, v in expected.items())
                       for row in (presentation, decision, record))
            or presentation.get("full_text_shown") is not True
            or decision.get("channel") != "direct-chat" or decision.get("author") != owner
            or decision.get("affirmative_verified") is not True
            or not re.search(r"\bprd\b", decision.get("message", ""), re.I)
            or decision.get("presentation") != fingerprint(presentation)
            or record.get("decision") != fingerprint(decision)
            or record.get("author") != recorder or record.get("status") != "Approved"):
        raise ValueError("incomplete or stale PRD approval")
    return dict(revision=digest, owner_verified=True, recorder_verified=True)


def simulated_records(doc):
    """Generate an explicitly synthetic example for the built-in booking case only."""
    key = dict(project=doc["project"], review=fingerprint(["example", doc]), revision=fingerprint(doc))
    presentation = dict(key, full_text_shown=True, link="specification.json")
    decision = dict(key, presentation=fingerprint(presentation), channel="direct-chat",
                    author="owner", message="I approve the example PRD", affirmative_verified=True)
    record = dict(key, decision=fingerprint(decision), author="recorder", status="Approved")
    return [presentation, decision, record]
