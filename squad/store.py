"""The service's memory: one SQLite file. A restart continues from here.

tickets  one row per Jira ticket: which step is next, and what is known so far
runs     one row per agent call, written BEFORE the call, so spend is never lost
actions  one row per outside write, also written first (see Engine.once)
notes    small facts: paused agents, questions an agent asked, last heartbeat, which alerts were sent
"""

import json
import sqlite3
import threading
import uuid
from pathlib import Path

from .errors import LostClaim

SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
  key TEXT PRIMARY KEY, project TEXT NOT NULL, round INTEGER NOT NULL,
  state TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
  base_sha TEXT, commit_sha TEXT, trees TEXT NOT NULL DEFAULT '[]',
  feedback TEXT, fixes INTEGER NOT NULL DEFAULT 0, refused TEXT NOT NULL DEFAULT '{}',
  summary TEXT, how_to_try TEXT, tests TEXT, files TEXT, pr_url TEXT, pr_number INTEGER,
  reason TEXT, misses INTEGER NOT NULL DEFAULT 0, wait_until REAL NOT NULL DEFAULT 0,
  claim TEXT, claim_until REAL NOT NULL DEFAULT 0,
  untold INTEGER NOT NULL DEFAULT 1, comment_id TEXT, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, key TEXT NOT NULL, round INTEGER NOT NULL, agent TEXT NOT NULL,
  started REAL NOT NULL, ended REAL, cap_usd REAL NOT NULL, cost_usd REAL, outcome TEXT
);
CREATE TABLE IF NOT EXISTS actions (
  key TEXT, round INTEGER, name TEXT, started REAL NOT NULL, result TEXT,
  PRIMARY KEY (key, round, name)
);
CREATE TABLE IF NOT EXISTS notes (name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# Added since the first version. An older database gets them when it is opened.
ADDED = {
    "epic": "TEXT",                        # the epic this ticket is worked on for
    "person": "TEXT",                      # who handed it over, and gets it back
    "mark": "INTEGER NOT NULL DEFAULT 0",  # Jira's last change when the squad acted: only later ones are news
    "handed": "TEXT",                      # what it was last given back for
    "stands": "TEXT",                      # the status the squad last left it in
    "approved": "REAL",                    # when that person approved it
    "root_sha": "TEXT",                    # the commit of the base branch under all of it
    "top_sha": "TEXT", "branch": "TEXT",   # what is published, and where
    "verdict": "TEXT",                     # what the reviewing agent said last, about which commit
    "needs_usd": "REAL",                   # set while it waits for this much room in the limit for 24 hours
}

# What counts against that limit: every run since a moment, and one without a known cost as the most it may cost.
SPENT = "(SELECT COALESCE(SUM(COALESCE(cost_usd, cap_usd)),0) FROM runs WHERE started >= ?)"

# States with a next step. The rest wait: "merging" for GitHub, "epic" for its tickets, the others for a person.
ACTIVE = ("build", "test", "publish", "check", "update", "show")


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        have = {row["name"] for row in self._run("PRAGMA table_info(tickets)")}
        for name, kind in ADDED.items():
            if name not in have:
                self._run(f"ALTER TABLE tickets ADD COLUMN {name} {kind}")

    def _run(self, sql: str, *values) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, values).fetchall()

    # Tickets

    def ticket(self, key: str):
        rows = self._run("SELECT * FROM tickets WHERE key=?", key)
        return rows[0] if rows else None

    def tickets(self) -> list[sqlite3.Row]:
        return self._run("SELECT * FROM tickets ORDER BY created")

    def start_round(self, key: str, project: str, title: str, body: str, now: float, state: str = "build",
                    person: str = "", mark: int = 0, epic: str | None = None, go_on: bool = False) -> bool:
        """Add a ticket, or start it again if its last round is over. Safe to repeat.

        With go_on the new round builds on what is already in the open pull request.
        """
        fresh = ("commit_sha=NULL, trees='[]', feedback=NULL, fixes=0, refused='{}', "
                 "tests=NULL, files=NULL, stands=NULL, handed=NULL, approved=NULL, verdict=NULL, "
                 "reason=NULL, misses=0, wait_until=0, claim=NULL, claim_until=0, untold=1, comment_id=NULL, ")
        fresh += "base_sha=top_sha, root_sha=NULL" if go_on else \
            "summary=NULL, how_to_try=NULL, base_sha=NULL, root_sha=NULL, top_sha=NULL, branch=NULL, pr_url=NULL, pr_number=NULL"
        return bool(self._run(
            "INSERT INTO tickets (key, project, round, state, title, body, created, person, mark, epic) "
            "VALUES (?,?,1,?,?,?,?,?,?,?) "
            f"ON CONFLICT(key) DO UPDATE SET round=round+1, state=excluded.state, title=excluded.title, "
            f"body=excluded.body, created=excluded.created, person=excluded.person, mark=excluded.mark, "
            f"epic=excluded.epic, {fresh} "
            f"WHERE state NOT IN {ACTIVE} AND claim_until < excluded.created RETURNING key",
            key, project, state, title, body, now, person, mark, epic))

    def part_of(self, epic: str) -> list[sqlite3.Row]:
        """The tickets worked on for this epic, in the order they were started."""
        return self._run("SELECT * FROM tickets WHERE epic=? ORDER BY created, rowid", epic)

    def claim(self, now: float, seconds: float, day_limit: float):
        """Take one ticket that has something to do. Two workers never get the same one.

        One that waits for the limit on 24 hours has something to do as soon as its next run fits in. That is only a
        look: run_started decides.
        """
        rows = self._run(
            "UPDATE tickets SET claim=?, claim_until=?, needs_usd=NULL WHERE key = ("
            f" SELECT key FROM tickets WHERE claim_until < ? AND wait_until <= ? "
            f" AND (needs_usd IS NULL OR {SPENT} + needs_usd <= ?)"
            f" AND (state IN {ACTIVE} OR untold=1) ORDER BY created LIMIT 1) RETURNING *",
            uuid.uuid4().hex, now + seconds, now, now, now - 24 * 3600, day_limit)
        return rows[0] if rows else None

    def look_again(self) -> None:
        """After a start the settings may allow more, or less for one run, so what tickets waited for is out of date."""
        self._run("UPDATE tickets SET needs_usd=NULL")

    def renew(self, ticket, now: float, seconds: float) -> bool:
        return bool(self._run("UPDATE tickets SET claim_until=? WHERE key=? AND claim=? RETURNING key",
                              now + seconds, ticket["key"], ticket["claim"]))

    def save(self, ticket, **changes):
        """Write to a ticket we hold. If the claim has moved on, nothing is written."""
        sets = ", ".join(f"{name}=?" for name in changes)
        rows = self._run(f"UPDATE tickets SET {sets} WHERE key=? AND claim=? RETURNING *",
                         *changes.values(), ticket["key"], ticket["claim"])
        if not rows:
            raise LostClaim(ticket["key"])
        return rows[0]

    def change(self, key: str, waits_in: str, now: float, **changes) -> bool:
        """Write to a ticket that waits in this state, unless a worker is busy with it."""
        sets = ", ".join(f"{name}=?" for name in changes)
        return bool(self._run(f"UPDATE tickets SET {sets}, wait_until=0 WHERE key=? AND state=? AND untold=0 "
                              "AND claim_until<? RETURNING key", *changes.values(), key, waits_in, now))

    # Agent runs and what they cost

    def run_started(self, ticket, agent: str, cap: float, day_limit: float, now: float) -> int | None:
        """Set the money aside, or return None if that would pass the limit for 24 hours. One statement, so
        two workers can't both take the last dollars."""
        rows = self._run(
            "INSERT INTO runs (key, round, agent, started, cap_usd) SELECT ?,?,?,?,? WHERE "
            f"{SPENT} + ? <= ? RETURNING id",
            ticket["key"], ticket["round"], agent, now, cap, now - 24 * 3600, cap, day_limit)
        return rows[0]["id"] if rows else None

    def run_ended(self, run: int, outcome: str, cost: float | None, now: float) -> None:
        self._run("UPDATE runs SET ended=?, outcome=?, cost_usd=? WHERE id=?", now, outcome, cost, run)

    def outcomes(self, ticket, outcome: str) -> int:
        return self._run("SELECT COUNT(*) n FROM runs WHERE key=? AND round=? AND outcome=?",
                         ticket["key"], ticket["round"], outcome)[0]["n"]

    def spent(self, ticket, parts: bool = False) -> dict:
        """All rounds of the ticket together, except for vanished, which is about this round.

        With parts, an epic's tickets count too.

        An unknown cost counts as the most that call was allowed to spend. Time lost to the provider is free.
        """
        row = self._run(
            "SELECT COALESCE(SUM(COALESCE(cost_usd, cap_usd)),0) usd, "
            " COALESCE(SUM(CASE WHEN outcome IN ('limit','outage','sign-in','not started') THEN 0 "
            "  ELSE COALESCE(ended,started)-started END),0)/60 minutes, COUNT(*) runs, "
            " COALESCE(SUM(ended IS NULL AND round=?),0) vanished, COALESCE(SUM(cost_usd IS NULL),0) unknown "
            "FROM runs WHERE key=? OR key IN (SELECT key FROM tickets WHERE epic=? AND ?)",
            ticket["round"], ticket["key"], ticket["key"], parts)[0]
        return dict(row)

    def spent_since(self, moment: float) -> float:
        return self._run(f"SELECT {SPENT} usd", moment)[0]["usd"]

    # Outside writes

    def action(self, ticket, name: str):
        rows = self._run("SELECT * FROM actions WHERE key=? AND round=? AND name=?",
                         ticket["key"], ticket["round"], name)
        return rows[0] if rows else None

    def action_started(self, ticket, name: str, now: float) -> None:
        self._run("INSERT OR IGNORE INTO actions VALUES (?,?,?,?,NULL)", ticket["key"], ticket["round"], name, now)

    def action_done(self, ticket, name: str, result) -> None:
        self._run("UPDATE actions SET result=? WHERE key=? AND round=? AND name=?",
                  json.dumps(result), ticket["key"], ticket["round"], name)

    # Notes

    def note(self, name: str):
        rows = self._run("SELECT value FROM notes WHERE name=?", name)
        return json.loads(rows[0]["value"]) if rows else None

    def set_note(self, name: str, value) -> None:
        if value is None:
            self._run("DELETE FROM notes WHERE name=?", name)
        else:
            self._run("INSERT OR REPLACE INTO notes VALUES (?,?)", name, json.dumps(value))
