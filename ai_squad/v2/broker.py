"""A single, bounded round-robin scheduler for private scheduler roots."""
from bisect import bisect_left
from contextlib import closing, contextmanager
import fcntl
from pathlib import Path
import sqlite3


@contextmanager
def _exclusive(root):
    folder = Path(root)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Keep the lock across callbacks. SQLite commits the cursor before each
    # callback so interruption cannot strand the following project.
    with (folder / "fixture-cycle.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        with closing(sqlite3.connect(folder / "fixture-cycle.db", isolation_level=None)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS rotation (id INTEGER PRIMARY KEY, "
                       "enabled INTEGER NOT NULL, cursor TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO rotation VALUES (1, 1, '')")
            yield db


def control(root, enabled):
    """Pause fixture scans for rollback or resume them, retaining all ledgers and the cursor."""
    if type(enabled) is not bool:
        raise ValueError("expected a boolean fixture dispatch setting")
    with _exclusive(root) as db:
        if db is None:
            return False
        db.execute("UPDATE rotation SET enabled=? WHERE id=1", (enabled,))
        return True


def run_cycle(root, projects, callback, *, capacity=1, drain=False):
    """Admit up to capacity projects reporting sends, visiting each project at most once.

    Each callback runs one bounded scan and retains responsibility for worker
    slots, spend, reservations and readback. A hold, idle scan or failed callback
    leaves room for another project. Never retry an uncertain scan in this cycle.
    """
    if (type(capacity) is not int or capacity < 0 or not isinstance(projects, list)
            or any(not isinstance(key, str) or not key.strip() or not key.isprintable()
                   for key in projects)):
        raise ValueError("invalid fixture projects or capacity")
    keys = sorted(set(projects))
    result = {"busy": False, "enabled": None, "order": [], "reports": {}, "errors": {}, "next": None}
    with _exclusive(root) as db:
        if db is None:
            return dict(result, busy=True)
        enabled, cursor = db.execute("SELECT enabled, cursor FROM rotation WHERE id=1").fetchone()
        result.update(enabled=bool(enabled), next=cursor or None)
        if not enabled or not keys:
            return result
        start = bisect_left(keys, cursor)
        queue = keys[start:] + keys[:start]
        for index, project in enumerate(queue):
            if not capacity and not drain:
                break
            if capacity:
                result["next"] = queue[(index + 1) % len(queue)]
                db.execute("UPDATE rotation SET cursor=? WHERE id=1", (result["next"],))
            result["order"].append(project)
            try:
                report = callback(project, capacity) if drain else callback(project)
                if not isinstance(report, dict) or report.get("project") != project:
                    raise ValueError("unverified project report")
                result["reports"][project] = report
                if report.get("sent"):
                    capacity -= 1
            except Exception as exc:
                result["errors"][project] = type(exc).__name__
    return result
