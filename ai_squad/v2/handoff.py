"""Read only the old dispatcher journal. This command has no dispatch path."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import re


def inspect_queue(path):
    """Produce a private comparison checkpoint. Never copy prompts or issue bodies."""
    path = Path(path).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        metadata = dict(db.execute("SELECT key,value FROM metadata"))
        binding = json.loads(metadata["project"])
        project = binding["project"]
        if not isinstance(project, str) or not project:
            raise ValueError("missing project")
        digest = hashlib.sha256()
        counts = {}
        uncertain = 0
        for row in db.execute("SELECT id,state,body,receipt,result FROM operations ORDER BY id"):
            key, state, body, receipt, result = row
            counts[state] = counts.get(state, 0) + 1
            if state != "settled" or not receipt or not result:
                uncertain += 1
            else:
                job, ack, end = map(json.loads, (body, receipt, result))
                if (job["id"] != key or not ack.get("native_id") or
                        ack["native_id"] != end.get("native_id") or
                        not ack.get("evidence") or not end.get("evidence") or any(r["reservation"] != key or r["target"] != job["target"]
                        for r in (ack, end))):
                    uncertain += 1
            digest.update(json.dumps(row, separators=(",", ":")).encode())
        pending = [r[0] for r in db.execute(
            "SELECT DISTINCT item FROM changes WHERE pending=1 ORDER BY item")]
        raw = digest.copy()
        for table, order in (("metadata", "key"), ("changes", "event"), ("findings", "subject,reason")):
            for row in db.execute(f"SELECT * FROM {table} ORDER BY {order}"):
                raw.update(json.dumps(row, separators=(",", ":")).encode())
                if table == "metadata" and row[0] == "cursor":
                    cursor = json.loads(row[1])
                    # Each successful old poll draws a new nonce, even at rest.
                    if (isinstance(cursor, dict) and cursor.get("format") == "ai-squad-monitor-v1"
                            and re.fullmatch("[a-f0-9]{32}", cursor.get("generation", ""))):
                        del cursor["generation"]
                        row = ("cursor", json.dumps(cursor, sort_keys=True, separators=(",", ":")))
                digest.update(json.dumps(row, separators=(",", ":")).encode())
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "reservation_rebinds" in tables and db.execute("SELECT 1 FROM reservation_rebinds").fetchone():
            raise ValueError("rebound reservation requires reconciliation")
        if "revisions" in tables:
            for row in db.execute("SELECT * FROM revisions ORDER BY item"):
                digest.update(json.dumps(row, separators=(",", ":")).encode())
        return dict(project=project, checkpoint=digest.hexdigest(), raw=raw.hexdigest(), operations=counts,
                    unresolved_operations=uncertain, pending_items=pending,
                    cutover_ready=False, mode="inventory-only")
