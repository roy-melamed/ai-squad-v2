"""Read only the old dispatcher journal. This command has no dispatch path."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3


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
                if (job["id"] != key or any(r["reservation"] != key or r["target"] != job["target"]
                        for r in (ack, end))):
                    uncertain += 1
            digest.update(json.dumps(row, separators=(",", ":")).encode())
        pending = [r[0] for r in db.execute(
            "SELECT DISTINCT item FROM changes WHERE pending=1 ORDER BY item")]
        for table, order in (("metadata", "key"), ("changes", "event"), ("findings", "subject,reason")):
            for row in db.execute(f"SELECT * FROM {table} ORDER BY {order}"):
                digest.update(json.dumps(row, separators=(",", ":")).encode())
        return dict(project=project, checkpoint=digest.hexdigest(), operations=counts,
                    unresolved_operations=uncertain, pending_items=pending,
                    cutover_ready=False, mode="inventory-only")
