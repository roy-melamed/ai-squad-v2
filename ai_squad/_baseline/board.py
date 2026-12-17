"""A local, transactional handoff queue. Only the adapter talks to an agent."""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import uuid

from .kit import read_kit, worker_prompts

ROLES = {
    "plan": "planner",
    "design": "architect",
    "build": "developer",
    "review": "reviewer",
    "test": "verifier",
}
NEXT = dict(plan="scope", design="build", build="review", review="test", test="accept")
REWORK = dict(plan="plan", design="plan", build="build", review="build", test="build")
PROMPTS = {
    "plan": "Write a small specification with acceptance checks, exclusions and open product decisions. Return a reference to it.",
    "design": "Read the approved specification. Document boundaries, dependencies, risks and a test plan. Flag any scope change.",
    "build": "Implement only the approved scope in isolated work. Run checks, commit the result and return evidence plus the full revision. Never merge.",
    "review": "Inspect the exact submitted revision. Compare the diff and CI with the acceptance criteria. Request changes for unresolved findings.",
    "test": "Check out the exact reviewed revision separately. Run the acceptance checks and negative cases. Report what actually ran and link the evidence.",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS prd_approvals(
    seq INTEGER PRIMARY KEY, project TEXT NOT NULL, digest TEXT NOT NULL,
    decision TEXT NOT NULL, approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS items(
    id TEXT PRIMARY KEY, brief TEXT NOT NULL, phase TEXT NOT NULL,
    revision TEXT, hold TEXT, active TEXT UNIQUE, generation INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS jobs(
    id TEXT PRIMARY KEY, item TEXT NOT NULL REFERENCES items(id), phase TEXT NOT NULL,
    generation INTEGER NOT NULL, packet TEXT NOT NULL, result TEXT,
    claimed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(item,generation)
);
CREATE TABLE IF NOT EXISTS events(
    seq INTEGER PRIMARY KEY, item TEXT NOT NULL REFERENCES items(id),
    kind TEXT NOT NULL, detail TEXT NOT NULL, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS observations(
    session TEXT NOT NULL, turn TEXT NOT NULL, job TEXT NOT NULL REFERENCES jobs(id),
    outcome TEXT NOT NULL, PRIMARY KEY(session,turn)
);
"""


def required(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("a nonempty string is required")
    return value.strip()


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def initialize(root, kit=None):
    folder = Path(root) / ".squad"
    config = {"coordinator": "coordinator", "roles": ROLES, "instructions": PROMPTS}
    files = read_kit(kit) if kit is not None else {"team.json": json.dumps(config, indent=2) + "\n"}
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name, content in files.items():
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf8")
    (folder / ".gitignore").write_text("*.sqlite3*\n", encoding="utf8")
    return folder


class Board:
    def __init__(self, root):
        folder = Path(root) / ".squad"
        self.root = Path(root).resolve()
        cfg = json.loads((folder / "team.json").read_text(encoding="utf8"))
        self.coordinator = required(cfg["coordinator"])
        self.roles, self.prompts = cfg["roles"], cfg["instructions"]
        for table in (self.roles, self.prompts):
            if set(table) != set(ROLES):
                raise ValueError("configure all five workflow phases")
            for value in table.values():
                required(value)
        if len({self.roles[k].strip().casefold() for k in ("build", "review", "test")}) != 3:
            raise ValueError("use distinct developer, reviewer and verifier roles")
        if "profiles" in cfg:
            self.prompts = worker_prompts(folder, cfg["profiles"], self.prompts)
        self.db = sqlite3.connect(folder / "board.sqlite3", timeout=10, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)

    @contextmanager
    def write(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def one(self, sql, *args):
        row = self.db.execute(sql, args).fetchone()
        if row is None:
            raise ValueError("unknown item or job")
        return dict(row)

    def item(self, key):
        return self.one("SELECT * FROM items WHERE id=?", key)

    def log(self, key, kind, **detail):
        self.db.execute("INSERT INTO events(item,kind,detail) VALUES(?,?,?)",
                        (key, kind, encode(detail)))

    def history(self, key):
        self.item(key)
        return [dict(r, detail=json.loads(r["detail"])) for r in self.db.execute(
            "SELECT seq,at,kind,detail FROM events WHERE item=? ORDER BY seq", (key,))]

    def status(self):
        return [dict(r) for r in self.db.execute(
            "SELECT i.*, j.claimed_at FROM items i LEFT JOIN jobs j ON i.active=j.id ORDER BY i.rowid")]

    def add(self, key, brief):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", key):
            raise ValueError("invalid item ID")
        brief = required(brief)
        with self.write():
            new = self.db.execute("INSERT OR IGNORE INTO items(id,brief,phase) VALUES(?,?,'plan')",
                                  (key, brief)).rowcount
            if self.item(key)["brief"] != brief:
                raise ValueError("item already exists with a different brief")
            if new:
                self.log(key, "added", brief=brief)
            return self.item(key)

    def read_prd(self):
        path = self.root / "PRD.md"
        if path.is_symlink() or not path.is_file():
            raise ValueError("write PRD.md at the project root and run approve-prd")
        data = path.read_bytes()
        text = data.decode("utf8")
        required(text)
        if any(not char.isprintable() and char not in "\r\n\t" for char in text):
            raise ValueError("PRD.md must be printable Markdown")
        return text, hashlib.sha256(data).hexdigest()

    def approve_prd(self, digest, decision):
        """Trusted owner input only. Never infer approval from a worker or ticket."""
        if required(decision).casefold().rstrip(".!") != "i approve the prd":
            raise ValueError("explicit PRD approval required")
        with self.write():
            if self.read_prd()[1] != digest:
                raise ValueError("PRD changed during review")
            prior = self.db.execute(
                "SELECT digest FROM prd_approvals WHERE project=? ORDER BY seq DESC LIMIT 1",
                (str(self.root),)).fetchone()
            if not prior or prior["digest"] != digest:
                self.db.execute("INSERT INTO prd_approvals(project,digest,decision) VALUES(?,?,?)",
                                (str(self.root), digest, decision))
        return {"approved": digest}

    def verified_prd(self):
        digest = self.read_prd()[1]
        approval = self.db.execute(
            "SELECT digest FROM prd_approvals WHERE project=? ORDER BY seq DESC LIMIT 1",
            (str(self.root),)).fetchone()
        if not approval or approval["digest"] != digest:
            raise ValueError("current PRD.md requires owner review with approve-prd")
        return digest

    def current_evidence(self, key, digest):
        prior = self.db.execute(
            "SELECT packet FROM jobs WHERE item=? ORDER BY generation DESC LIMIT 1",
            (key,)).fetchone()
        if not prior or json.loads(prior["packet"]).get("prd_sha256") != digest:
            raise ValueError("prior evidence belongs to another PRD; retire or replan the item")

    def claim(self, key=None, *, manual_test=False):
        with self.write():
            rows = self.db.execute("""
                SELECT * FROM items WHERE active IS NULL AND hold IS NULL
                AND phase IN ('plan','design','build','review','test')
                AND (? IS NULL OR id=?) AND (phase != 'test' OR ? = 0)
                ORDER BY generation,rowid
            """, (key, key, manual_test)).fetchall()
            if not rows:
                return None
            digest = self.verified_prd()
            for row in rows:
                phase = row["phase"]
                if phase != "plan":
                    try:
                        self.current_evidence(row["id"], digest)
                    except ValueError:
                        if key is not None:
                            raise
                        continue
                break
            else:
                return None
            key, job = row["id"], uuid.uuid4().hex
            packet = dict(prd_sha256=digest, job=job, item=key, phase=phase, role=self.roles[phase],
                          coordinator=self.coordinator, instruction=self.prompts[phase],
                          brief=row["brief"], revision=row["revision"], history=self.history(key))
            self.db.execute("INSERT INTO jobs(id,item,phase,generation,packet) VALUES(?,?,?,?,?)",
                            (job, key, phase, row["generation"], encode(packet)))
            self.db.execute("UPDATE items SET active=? WHERE id=?", (job, key))
            self.log(key, "claimed", job=job, role=packet["role"], phase=phase)
            return packet

    def report(self, job, outcome, evidence, revision=None):
        if outcome not in ("pass", "changes", "blocked", "refused"):
            raise ValueError("invalid worker outcome")
        result = dict(outcome=outcome, evidence=required(evidence), revision=revision)
        with self.write():
            work = self.one("SELECT * FROM jobs WHERE id=?", job)
            item = self.item(work["item"])
            key, phase = item["id"], work["phase"]
            if work["result"] is not None:
                if work["result"] != encode(result):
                    raise ValueError("conflicting result for finished job")
                return item
            if item["active"] != job or item["hold"]:
                raise ValueError("job is no longer active")
            if outcome in ("pass", "changes"):
                expected = json.loads(work["packet"]).get("prd_sha256")
                if self.verified_prd() != expected:
                    raise ValueError("job predates this PRD approval; reconcile it as blocked")
            head = item["revision"]
            if phase in ("review", "test") and outcome in ("pass", "changes"):
                if not head or revision != head:
                    raise ValueError("result must match the exact submitted revision")
            if phase == "build" and outcome == "pass":
                if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision):
                    raise ValueError("expected a full lowercase Git revision")
                head = revision
            hold = outcome if outcome in ("refused", "blocked") else None
            target = phase if hold else NEXT[phase] if outcome == "pass" else REWORK[phase]
            self.db.execute("UPDATE jobs SET result=? WHERE id=?", (encode(result), job))
            self.db.execute("""UPDATE items SET phase=?,revision=?,hold=?,active=NULL,
                             generation=generation+1 WHERE id=?""",
                            (target, None if target in ("plan", "build") else head, hold, key))
            self.log(key, "reported", job=job, phase=phase, **result)
            return self.item(key)

    def observe(self, job, session, turn, outcome):
        """Record one terminal coordinator follow-up independently of the worker."""
        session, turn = required(session), required(turn)
        if outcome not in ("ok", "refused", "blocked"):
            raise ValueError("expected a normalized terminal outcome")
        with self.write():
            work = self.one("SELECT * FROM jobs WHERE id=?", job)
            if not work["result"]:
                raise ValueError("worker has not returned")
            item = self.item(work["item"])
            key = item["id"]
            new = self.db.execute("INSERT OR IGNORE INTO observations VALUES(?,?,?,?)",
                                  (session, turn, job, outcome)).rowcount
            if not new:
                before = self.one("SELECT job,outcome FROM observations WHERE session=? AND turn=?",
                                  session, turn)
                if before != dict(job=job, outcome=outcome):
                    raise ValueError("conflicting terminal event")
                return item
            current = (work["generation"] + 1 == item["generation"] and not item["active"]
                       and not item["hold"] and item["phase"] != "closed")
            if current and outcome != "ok":
                self.db.execute("UPDATE items SET hold=? WHERE id=?", (outcome, key))
            self.log(key, "observed", job=job, session=session, turn=turn,
                     outcome=outcome, applied=current and outcome != "ok")
            return self.item(key)

    def decide(self, key, action, reason, revision=None):
        reason = required(reason)
        with self.write():
            item = self.item(key)
            phase = item["phase"]
            if phase == "closed" or item["active"]:
                raise ValueError("cannot change closed or in-flight work")
            if action in ("approve", "resume"):
                digest = self.verified_prd()
                if phase != "plan":
                    self.current_evidence(key, digest)
            if action == "drop":
                target = "closed"
            elif action == "replan" and item["hold"] != "refused":
                self.verified_prd()
                target = "plan"
            elif item["hold"]:
                if action != "resume" or item["hold"] == "refused":
                    raise ValueError("a refusal stays held; only retirement is available")
                target = phase
            elif action == "revise" and phase in ("scope", "accept"):
                target = "plan" if phase == "scope" else "build"
            elif action == "approve" and phase == "scope":
                target = "design"
            elif action == "approve" and phase == "accept" and revision == item["revision"]:
                target = "closed"
            else:
                raise ValueError("invalid decision or wrong revision")
            self.db.execute("""UPDATE items SET phase=?,hold=NULL,revision=?,generation=generation+1
                             WHERE id=?""", (target, None if target in ("plan","build")
                                             else item["revision"], key))
            self.log(key, "decision", action=action, phase=phase, reason=reason, revision=revision)
            return self.item(key)
