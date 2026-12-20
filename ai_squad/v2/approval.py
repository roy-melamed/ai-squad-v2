"""Bind the isolated pilot to the exact planning question and original answer."""

from .learning import fingerprint


def approval(document, presentation, decision, record, *, owner, recorder):
    """The caller must verify provenance and resolved questions in context.

    Only synthetic decisions are accepted in this pilot. A fixture cannot authorize live work.
    """
    digest = fingerprint(document)
    expected = {"project": document["project"], "review": presentation["review"], "revision": digest}
    if (document.get("fixture") is not True or not owner or not recorder or owner == recorder
            or not presentation["review"] or not presentation.get("questions")
            or not all(all(row.get(k) == v for k, v in expected.items())
                       for row in (presentation, decision, record))
            or presentation.get("open") != []
            or decision.get("channel") != "direct-chat" or decision.get("author") != owner
            or decision.get("affirmative_verified") is not True
            or decision.get("message") != presentation.get("answer") or not decision.get("message")
            or decision.get("presentation") != fingerprint(presentation)
            or record.get("decision") != fingerprint(decision)
            or record.get("author") != recorder or record.get("status") != "Resolved"):
        raise ValueError("incomplete or stale interview")
    return dict(revision=digest, owner_verified=True, recorder_verified=True)


def simulated_records(doc):
    """Generate an explicitly synthetic example for the built-in booking case only."""
    key = dict(project=doc["project"], review=fingerprint(["example", doc]), revision=fingerprint(doc))
    presentation = dict(key, questions=["Can two people reserve one seat?"], open=[], answer="No")
    decision = dict(key, presentation=fingerprint(presentation), channel="direct-chat",
                    author="owner", message="No", affirmative_verified=True)
    record = dict(key, decision=fingerprint(decision), author="recorder", status="Resolved")
    return [presentation, decision, record]
