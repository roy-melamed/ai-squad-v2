"""Durable reservation and receipt ledger for the V2 supervisor.

Only a successful new reservation grants a single delivery attempt. A caller
recovering an existing reservation must read back its native effects.
"""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3


_LABELS = ("id", "project", "outcome", "criterion", "revision", "worker", "action")
_FIELDS = (*_LABELS, "packet")
_STATUSES = ("received", "pass", "fail", "refused")


def _label(value):
    return isinstance(value, str) and bool(value.strip()) and value.isprintable()


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Ledger:
    """Keep one private SQLite file per project under the state directory.

    Reservation IDs are stable operation identities supplied by the supervisor.
    Database failures propagate so the caller can stop delivery for the project.
    """

    def __init__(self, root, project, *, existing=False):
        if not _label(project):
            raise ValueError("invalid project identity")
        self.project = project
        root = Path(root).resolve()
        root.mkdir(mode=0o700, exist_ok=True)
        digest = sha256(project.encode()).hexdigest()
        self.path = root / f"live-ledger-{digest}.sqlite3"
        if existing:
            info = self.path.lstat()
            if (not self.path.is_file() or self.path.is_symlink() or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or not info.st_size):
                raise ValueError("invalid existing ledger")
            with self._db() as db:
                if (db.execute("PRAGMA quick_check").fetchall() != [("ok",)]
                        or db.execute("SELECT singleton,project FROM binding").fetchall() != [(1, project)]):
                    raise ValueError("journal integrity failure")
                db.execute("SELECT id,body,acknowledgment,terminal FROM jobs LIMIT 0")
            return
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with self._db(write=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS binding (singleton INTEGER PRIMARY KEY, project TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO binding VALUES (1, ?)", (project,))
            if db.execute("SELECT project FROM binding WHERE singleton = 1").fetchone() != (project,):
                raise ValueError("ledger belongs to a different project")
            db.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY NOT NULL,
                    body TEXT NOT NULL,
                    acknowledgment TEXT,
                    terminal TEXT
                )
            """)
        _sync_directory(root)
        _sync_directory(root.parent)

    @contextmanager
    def _db(self, *, write=False):
        # rw mode prevents accidental recreation of a lost authority ledger.
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True)) as db, db:
            if write:
                db.execute("PRAGMA synchronous = EXTRA")
                db.execute("BEGIN IMMEDIATE")
            yield db

    def _job_body(self, job):
        if (not isinstance(job, dict) or set(job) != set(_FIELDS)
                or job["project"] != self.project
                or not all(_label(job[key]) for key in _LABELS)
                or not isinstance(job["packet"], dict)):
            return None
        try:
            return _encode(job)
        except (TypeError, ValueError, RecursionError):
            return None

    def reserve(self, job):
        """Return true only for the caller that durably admits this operation."""
        body = self._job_body(job)
        if body is None:
            return False
        with self._db(write=True) as db:
            inserted = db.execute("INSERT OR IGNORE INTO jobs (id, body) VALUES (?, ?)",
                                  (job["id"], body)).rowcount
        return inserted == 1

    def pending(self):
        """Return admitted jobs without a verified terminal receipt."""
        with self._db() as db:
            return [json.loads(body) for (body,) in db.execute(
                "SELECT body FROM jobs WHERE terminal IS NULL ORDER BY rowid"
            )]

    def rows(self):
        """Return each job paired with its latest verified receipt, if any."""
        with self._db() as db:
            return [(json.loads(body), json.loads(receipt) if receipt else None)
                    for body, receipt in db.execute(
                        "SELECT body, COALESCE(terminal, acknowledgment) FROM jobs ORDER BY rowid"
                    )]

    def observe(self, job, receipt):
        """Persist matching evidence or accept an exact duplicate idempotently."""
        body = self._job_body(job)
        if (body is None or not isinstance(receipt, dict)
                or receipt.get("status") not in _STATUSES
                or not all(_label(receipt.get(key)) for key in ("native_id", "evidence"))):
            return False
        try:
            if _encode({key: receipt[key] for key in _FIELDS}) != body:
                return False
            encoded = _encode(receipt)
        except (KeyError, TypeError, ValueError, RecursionError):
            return False
        with self._db(write=True) as db:
            row = db.execute(
                "SELECT body, acknowledgment, terminal FROM jobs WHERE id = ?", (job["id"],),
            ).fetchone()
            if row is None or row[0] != body:
                return False
            _, acknowledgment, terminal = row
            if encoded in (acknowledgment, terminal):
                return True
            if terminal is not None:
                return False
            if receipt["status"] == "received":
                if acknowledgment is not None:
                    return False
                db.execute("UPDATE jobs SET acknowledgment = ? WHERE id = ?", (encoded, job["id"]))
            else:
                if acknowledgment is not None and json.loads(acknowledgment)["native_id"] != receipt["native_id"]:
                    return False
                db.execute("UPDATE jobs SET terminal = ? WHERE id = ?", (encoded, job["id"]))
            return True
