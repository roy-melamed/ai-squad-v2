"""Private pilot artifacts. Cleanup can only evict recoverable scratch entries."""

import hashlib
import json
from contextlib import closing
import sqlite3


def fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


class Archive:
    """Never walk or delete files in working copies. IDs describe immutable content."""

    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS objects(
                    id TEXT PRIMARY KEY, kind TEXT, body TEXT, backup TEXT);
                CREATE TABLE IF NOT EXISTS refs(
                    source TEXT, target TEXT, PRIMARY KEY(source,target));
                CREATE TABLE IF NOT EXISTS policy(
                    seq INTEGER PRIMARY KEY, version TEXT, evidence TEXT, decision TEXT);
            """)

    def put(self, kind, data, references=()):
        links = sorted(set(references))
        key = fingerprint([kind, data, links])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for ref in links:
                if not db.execute("SELECT 1 FROM objects WHERE id=?", (ref,)).fetchone():
                    raise ValueError("missing artifact reference")
            db.execute("INSERT OR IGNORE INTO objects VALUES (?,?,?,NULL)",
                       (key, kind, json.dumps(data)))
            db.executemany("INSERT OR IGNORE INTO refs VALUES (?,?)", ((key, r) for r in links))
        return key

    def get(self, key):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT kind,coalesce(body,backup) FROM objects WHERE id=?", (key,)).fetchone()
            if not row:
                raise KeyError(key)
            links = [r[0] for r in db.execute("SELECT target FROM refs WHERE source=? ORDER BY target", (key,))]
            data = json.loads(row[1])
            if fingerprint([row[0], data, links]) != key:
                raise ValueError("artifact changed")
            return data

    def preview(self):
        """Back up and check only unreferenced, explicitly disposable drafts."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""UPDATE objects SET backup=body WHERE kind='scratch' AND body IS NOT NULL
                          AND NOT EXISTS (SELECT 1 FROM refs WHERE target=objects.id)""")
            return self._eligible(db)

    @staticmethod
    def _eligible(db):
        keys = []
        for key, raw in db.execute("""SELECT id,backup FROM objects WHERE kind='scratch'
                AND backup=body AND NOT EXISTS (SELECT 1 FROM refs WHERE target=objects.id)
                ORDER BY id"""):
            refs = [r[0] for r in db.execute("SELECT target FROM refs WHERE source=? ORDER BY target", (key,))]
            if fingerprint(["scratch", json.loads(raw), refs]) != key:
                raise ValueError("cannot restore draft")
            keys.append(key)
        return keys

    def evict(self, authorized_ids):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            allowed = set(authorized_ids)
            if not allowed.issubset(self._eligible(db)):
                raise ValueError("unrecoverable or protected artifact")
            db.executemany("UPDATE objects SET body=NULL WHERE id=?", ((k,) for k in allowed))

    def adopt(self, version, evaluation, decision, owner):
        """Use verified fixture events only. Rollback is another explicit adoption."""
        if (not owner or not version or decision.get("author") != owner
                or decision.get("verified") is not True or decision.get("action") != "approve-policy"
                or decision.get("version") != version or decision.get("evaluation") != fingerprint(evaluation)
                or evaluation.get("version") != version or not evaluation.get("passed")):
            raise ValueError("need successful evaluation and matching policy approval")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT version FROM policy ORDER BY seq DESC LIMIT 1").fetchone()
            if decision.get("previous") != (current[0] if current else None):
                raise ValueError("policy changed")
            db.execute("INSERT INTO policy(version,evidence,decision) VALUES (?,?,?)",
                       (version, json.dumps(evaluation), json.dumps(decision)))

    def current(self):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT version FROM policy ORDER BY seq DESC LIMIT 1").fetchone()
            return row[0] if row else None


def evaluate(policy, historical, unseen):
    """Replay labeled examples locally, without workers or external effects."""
    from .core import select
    past, new = list(historical), list(unseen)
    ids = [fingerprint([case["snapshot"], case["proposals"], case["capacity"]]) for case in past + new]
    if not past or not new or len(ids) != len(set(ids)):
        raise ValueError("need distinct historical and unseen cases")
    results = [select(c["snapshot"], c["proposals"], policy, c["capacity"]) == c["expected"]
               for c in past + new]
    return {"version": fingerprint(policy), "cases": ids, "results": results,
            "past_count": len(past), "passed": all(results)}
