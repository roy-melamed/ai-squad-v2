"""One disposable Linux process per capability lease.

Pass EphemeralWorker a private directory and a trusted JSON configuration
with project, repository, generation, capacity, timeout (seconds per exchange),
lease_seconds (total lifetime) and profiles. Each profile names a stable
worker alias, independent principal, capabilities, absolute executable and
lowercase sha256 of its bytes. Use existing=True when resuming that directory.
Use a fresh directory for a new grant. Never recreate lost state on restart.

The pinned executable is a trusted adapter responsible for checking its
actual principal, permitted workspace and capabilities. Give it a dedicated
OS sandbox in deployment. An empty environment and fresh cwd isolate job
files but cannot confine code running with the scheduler's privileges.

For provision, one work operation and retire, stdin carries one JSON line
with job, binding and native_id. Echo the job fields, native_id, status and
an immutable evidence reference on stdout. Provision pass must also echo
binding. Work and retirement must echo session and lease. Repair pass adds
candidate. An optional received line precedes pass, fail or refused.
Exit successfully on retirement. No standing sessions or discovery probes.

A short-lived supervisor owns the pipes across scheduler restarts. The
private SQLite mailbox records intent before launch or delivery. Each slot
is write-once and only its original supervisor may consume it. Losing that
supervisor requires reconciliation, never a second launch.
"""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import secrets
import select
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time


_ACTIONS = ("assess", "repair", "review", "test", "investigate")
_LIMIT = 1_000_000
_ERRORS = (ValueError, TypeError, KeyError, AttributeError, RecursionError, OSError,
           sqlite3.Error, subprocess.SubprocessError)


def _require(valid):
    if not valid:
        raise ValueError("invalid worker identity, operation or response")


def _label(value):
    return isinstance(value, str) and value.isprintable() and bool(value.strip())


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _unique(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _private(path):
    info = path.lstat()
    _require(info.st_uid == os.getuid() and not info.st_mode & 0o077
             and not stat.S_ISLNK(info.st_mode))


@contextmanager
def _database(path, *, write=False):
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0.5)) as db, db:
        if write:
            db.execute("PRAGMA synchronous=EXTRA")
            db.execute("BEGIN IMMEDIATE")
        yield db


@contextmanager
def _executable(profile):
    # Execute the same open file we verified, even if its pathname is replaced.
    fd = os.open(profile["executable"], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as source:
        mode = os.fstat(fd).st_mode
        _require(stat.S_ISREG(mode) and mode & 0o111 and not mode & 0o022)
        digest = sha256()
        for chunk in iter(lambda: source.read(65536), b""):
            digest.update(chunk)
        _require(digest.hexdigest() == profile["sha256"])
        source.seek(0)
        yield fd


class EphemeralWorker:
    def __init__(self, root, config, *, existing=False):
        settings = {k: config[k] for k in ("project", "repository", "generation", "capacity",
                                           "timeout", "lease_seconds", "profiles")}
        self.config = cfg = json.loads(_encode(settings))
        _require(all(_label(cfg[k]) for k in ("project", "repository", "generation"))
                 and type(cfg["capacity"]) is int and cfg["capacity"] >= 0)
        for key in ("timeout", "lease_seconds"):
            _require(type(cfg[key]) in (int, float) and math.isfinite(cfg[key]) and cfg[key] > 0)
        profiles = cfg["profiles"]
        _require(isinstance(profiles, list))
        for field in ("worker", "principal"):
            _require(all(_label(p[field]) for p in profiles)
                     and len({p[field] for p in profiles}) == len(profiles))
        for p in profiles:
            _require(isinstance(p["capabilities"], list) and p["capabilities"]
                     and set(p["capabilities"]) <= set(_ACTIONS)
                     and Path(p["executable"]).is_absolute()
                     and re.fullmatch("[0-9a-f]{64}", p["sha256"]))
        root = Path(root).absolute()
        self.path = root / "leases.sqlite3"
        if not existing:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        _private(root)
        if not existing:
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
            with _database(self.path, write=True) as db:
                db.execute("CREATE TABLE settings (config TEXT)")
                db.execute("INSERT INTO settings VALUES (?)", (_encode(cfg),))
                db.execute("""CREATE TABLE leases (
                    id TEXT PRIMARY KEY, principal TEXT, binding TEXT,
                    claimed INTEGER DEFAULT 0, live INTEGER DEFAULT 1, identity TEXT)""")
                db.execute("""CREATE TABLE requests (
                    id TEXT PRIMARY KEY, lease TEXT, step INTEGER, job TEXT, native TEXT UNIQUE,
                    deadline REAL, ack TEXT, terminal TEXT, UNIQUE(lease,step))""")
            fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        _private(self.path)
        with _database(self.path) as db:
            _require(db.execute("SELECT config FROM settings").fetchall() == [(_encode(cfg),)]
                     and db.execute("PRAGMA quick_check").fetchall() == [("ok",)])

    def discover(self, project, repository):
        if project != self.config["project"] or repository != self.config["repository"]:
            return []
        with _database(self.path) as db:
            rows = db.execute("""SELECT binding,identity,terminal FROM leases JOIN requests
                ON requests.lease=leases.id WHERE live=1 AND step=0 AND terminal IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM requests w WHERE w.lease=leases.id AND w.step>0)
                ORDER BY principal""")
            return [json.loads(binding) for binding, identity, result in rows
                    if json.loads(result)["status"] == "pass" and _alive(identity)]

    def _profile(self, db, phase, exclude):
        _require(phase in _ACTIONS and isinstance(exclude, list) and all(map(_label, exclude)))
        busy = db.execute("SELECT principal FROM leases WHERE live=1").fetchall()
        if len(busy) >= self.config["capacity"]:
            return None
        for profile in sorted(self.config["profiles"], key=lambda p: p["worker"]):
            if (phase in profile["capabilities"] and profile["principal"] not in exclude
                    and (profile["principal"],) not in busy):
                try:
                    with _executable(profile):
                        return profile
                except (OSError, ValueError):
                    continue
        return None

    def available(self, project, repository, phase, exclude):
        if project != self.config["project"] or repository != self.config["repository"]:
            return False
        with _database(self.path) as db:
            return self._profile(db, phase, exclude) is not None

    def provision(self, job):
        return self._submit(job, 0)

    def send(self, job, packet):
        return self._submit(job, 1, packet)

    def retire(self, job):
        return self._submit(job, 2)

    def _reserve(self, db, job, step, deadline):
        packet = job["packet"]
        lease, native = secrets.token_hex(16), secrets.token_hex(16)
        terminal = None
        if step == 0:
            profile = self._profile(db, packet["phase"], packet["exclude"])
            if profile is None:
                terminal = _encode(dict(job, native_id=native, status="fail",
                                        evidence="worker unavailable"))
            else:
                binding = {k: profile[k] for k in ("worker", "principal", "capabilities")}
                binding.update(project=job["project"], repository=packet["repository"],
                               lease=lease, session=secrets.token_hex(16), verified=True)
                db.execute("INSERT INTO leases(id,principal,binding) VALUES (?,?,?)",
                           (lease, binding["principal"], _encode(binding)))
        else:
            binding = packet["binding"]
            lease = binding["lease"]
            row = db.execute("""SELECT binding,job,terminal,identity,live FROM leases JOIN requests
                ON leases.id=requests.lease WHERE lease=?
                ORDER BY step DESC LIMIT 1""", (lease,)).fetchone()
            _require(row and row[0] == _encode(binding) and row[2]
                     and job["worker"] == binding["worker"])
            if row[4]:
                _require(_alive(row[3]))
            else:
                # A dead lease is proof only for an unused, settled provision.
                _require(step == 2 and json.loads(row[1])["action"] == "provision"
                         and row[3] and not _alive(row[3]))
                terminal = _encode(dict(job, native_id=native, status="pass",
                                        session=binding["session"], lease=lease,
                                        evidence="unused lease closed"))
            prior = json.loads(row[1])
            _require(all(job[k] == prior[k] for k in ("outcome", "criterion", "revision")))
            if prior["action"] == "provision":
                _require(json.loads(row[2])["status"] == "pass")
            if step == 1:
                _require(prior["action"] == "provision" and job["action"] == packet["phase"]
                         and all(_encode(packet[k]) == _encode(value)
                                 for k, value in prior["packet"].items() if k != "operation"))
            else:
                # A superseded input can cancel an unused, verified provision.
                _require(packet.get("work", prior["id"] if prior["action"] in _ACTIONS else None)
                         == prior["id"])
        db.execute("""INSERT INTO requests(id,lease,step,job,native,deadline,terminal)
                      VALUES (?,?,?,?,?,?,?)""",
                   (job["id"], lease, step, _encode(job), native, deadline, terminal))
        return lease if step == 0 and not terminal else None

    def _submit(self, job, step, packet=None):
        try:
            body = _encode(job)
            job = json.loads(body)
            cfg = self.config
            labels = ("id", "project", "worker", "outcome", "criterion", "revision", "action")
            _require(len(body) < _LIMIT and set(job) == {*labels, "packet"}
                     and all(_label(job[k]) for k in labels)
                     and job["project"] == cfg["project"]
                     and all(job["packet"][k] == cfg[k] for k in ("repository", "generation"))
                     and job["packet"].get("operation", job["action"]) == job["action"]
                     and job["action"] in (("provision",), _ACTIONS, ("retire",))[step]
                     and (step != 1 or _encode(packet) == _encode(job["packet"])))
            deadline = time.monotonic() + cfg["timeout"]
            with _database(self.path, write=True) as db:
                _require(db.execute("SELECT config FROM settings").fetchone() == (_encode(cfg),))
                if db.execute("SELECT 1 FROM requests WHERE id=?", (job["id"],)).fetchone():
                    return self.readback(job)
                launch = self._reserve(db, job, step, deadline)
            if launch:
                child = subprocess.Popen([sys.executable, "-I", str(Path(__file__).resolve()),
                                          str(self.path), launch], start_new_session=True, env={},
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL)
                threading.Thread(target=child.wait, daemon=True).start()
            # The reservation is committed. Retry transient mailbox reads only,
            # never the reservation, process start or native operation.
            while True:
                try:
                    receipt, live = self._read(job)
                except sqlite3.OperationalError as exc:
                    if str(exc) not in ("database is locked", "database is busy"):
                        raise
                else:
                    if receipt or not live:
                        return receipt
                time.sleep(min(0.02, _left(deadline)))
        except _ERRORS:
            return None

    def _read(self, job):
        with _database(self.path) as db:
            row = db.execute("""SELECT COALESCE(terminal,ack),live FROM requests
                LEFT JOIN leases ON requests.lease=leases.id
                WHERE requests.id=? AND job=?""", (job["id"], _encode(job))).fetchone()
            _require(row)
            return json.loads(row[0]) if row[0] else None, row[1]

    def closed_setup(self, job):
        """Only a supervised exit before any response or work can release setup."""
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            row = db.execute("""SELECT identity FROM requests JOIN leases ON requests.lease=leases.id
                WHERE requests.id=? AND job=? AND step=0 AND claimed=1 AND live=0
                AND ack IS NULL AND terminal IS NULL
                AND NOT EXISTS (SELECT 1 FROM requests r WHERE r.lease=leases.id AND r.step!=0)""",
                (job["id"], _encode(job))).fetchone()
        return bool(row and _stopped(row[0]))

    def closed_ack(self, job, receipt):
        """An expired deadline alone can never release a received reservation."""
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            row = db.execute("""SELECT identity FROM requests JOIN leases ON requests.lease=leases.id
                WHERE requests.id=? AND job=? AND step=1 AND claimed=1 AND live=0
                AND lease=? AND binding=? AND ack=? AND terminal IS NULL
                AND NOT EXISTS (SELECT 1 FROM requests r WHERE r.lease=leases.id AND r.step=2)""",
                (job["id"], _encode(job), receipt["lease"], _encode(job["packet"]["binding"]),
                 _encode(receipt))).fetchone()
            return bool(row and _stopped(row[0]))

    def stalled(self, job):
        """A verified acknowledgment remains evidence even when a worker disappears."""
        with _database(self.path) as db:
            row = db.execute("""SELECT live,identity,deadline,terminal FROM requests
                LEFT JOIN leases ON requests.lease=leases.id
                WHERE requests.id=? AND job=?""", (job["id"], _encode(job))).fetchone()
            return not row or (row[3] is None and
                               (not row[0] or not _alive(row[1]) or time.monotonic() >= row[2]))

    def readback(self, job):
        try:
            return self._read(job)[0]
        except _ERRORS:
            return None


def _left(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("expired worker lease")
    return remaining


def _reply(proc, request, deadline):
    data = bytearray()
    job, binding = request["job"], request["binding"]
    while True:
        while b"\n" not in data:
            _require(select.select([proc.stdout], [], [], _left(deadline))[0])
            chunk = os.read(proc.stdout.fileno(), 65536)
            _require(chunk and len(data) + len(chunk) <= _LIMIT)
            data.extend(chunk)
        line, _, data = data.partition(b"\n")
        receipt = json.loads(line, object_pairs_hook=_unique)
        status = receipt["status"]
        _require(status in ("received", "pass", "fail", "refused")
                 and receipt["native_id"] == request["native_id"] and _label(receipt["evidence"]))
        expected = dict(job, status=status, evidence=receipt["evidence"], native_id=request["native_id"])
        if job["action"] != "provision":
            expected.update(session=binding["session"], lease=binding["lease"])
        elif status == "pass":
            expected.update(binding=binding)
        if job["action"] == "repair" and status == "pass":
            _require(_label(receipt["candidate"]) and receipt["candidate"] != job["revision"])
            expected.update(candidate=receipt["candidate"])
        _require(_encode(expected) == _encode(receipt))
        _require(status == "received" or not data)
        yield receipt
        if status != "received":
            return


def _exchange(path, proc, request, deadline):
    job = request["job"]
    remaining = memoryview((_encode(request) + "\n").encode())
    while remaining:
        _require(select.select([], [proc.stdin], [], _left(deadline))[1])
        remaining = remaining[os.write(proc.stdin.fileno(), remaining[:4096]):]
    for index, result in enumerate(_reply(proc, request, deadline)):
        if result["status"] == "received":
            _require(index == 0)
            with _database(path, write=True) as db:
                db.execute("UPDATE requests SET ack=? WHERE id=?", (_encode(result), job["id"]))
    if job["action"] == "retire" and result["status"] == "pass":
        proc.stdin.close()
        _require(proc.wait(timeout=_left(deadline)) == 0)
        _require(select.select([proc.stdout], [], [], _left(deadline))[0]
                 and not os.read(proc.stdout.fileno(), 1))
    if job["action"] == "provision" and result["status"] == "pass":
        _require(proc.poll() is None)
    _left(deadline)
    with _database(path, write=True) as db:
        db.execute("UPDATE requests SET terminal=? WHERE id=?", (_encode(result), job["id"]))
        if job["action"] == "retire":
            db.execute("UPDATE leases SET live=0 WHERE id=?", (request["binding"]["lease"],))
    return result["status"]


def _identity(pid):
    # Linux procfs field 22 distinguishes a recycled PID.
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    _require(fields[0] not in ("X", "Z"))
    return _encode([pid, fields[19]])


def _stopped(identity):
    """Positive evidence of exit or PID reuse, never just a failed liveness check."""
    try:
        pid, start = json.loads(identity)
        if (type(pid) is not int or not 0 < pid < 2**31 or not isinstance(start, str)
                or not re.fullmatch(r"0|[1-9][0-9]{0,19}", start)
                or _encode([pid, start]) != identity):
            return False
        try:
            current = _identity(pid)
        except FileNotFoundError:
            return True
        observed = json.loads(current)[1]
        return bool(re.fullmatch(r"0|[1-9][0-9]{0,19}", observed) and observed != start)
    except (OSError, TypeError, ValueError, IndexError, KeyError, RecursionError):
        return False


def _alive(identity):
    try:
        return _identity(json.loads(identity)[0]) == identity
    except _ERRORS:
        return False


def _serve(path, lease, binding, cfg, profile):
    expires = time.monotonic() + cfg["lease_seconds"]
    workspace = path.parent / lease
    workspace.mkdir(mode=0o700)
    env = {"PATH": os.defpath, "HOME": str(workspace), "TMPDIR": str(workspace)}
    with _executable(profile) as fd:
        proc = subprocess.Popen([f"/proc/self/fd/{fd}"], pass_fds=(fd,), cwd=workspace,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                start_new_session=True, env=env, umask=0o077)

        try:
            with _database(path, write=True) as db:
                db.execute("UPDATE leases SET identity=? WHERE id=?", (_identity(proc.pid), lease))
            for step in range(3):
                while proc.poll() is None:
                    with _database(path) as db:
                        row = db.execute("""SELECT job,native,deadline FROM requests
                            WHERE lease=? AND step>=? ORDER BY step LIMIT 1""", (lease, step)).fetchone()
                    if row:
                        break
                    time.sleep(min(0.05, _left(expires)))
                else:
                    return
                request = dict(job=json.loads(row[0]), binding=binding, native_id=row[1])
                status = _exchange(path, proc, request, min(expires, row[2]))
                if request["job"]["action"] == "retire":
                    return True  # _exchange atomically recorded the result and closed the lease.
                if step == 0 and status != "pass":
                    return
        finally:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            proc.wait(timeout=1)
            proc.stdin.close()
            proc.stdout.close()


def _supervise(path, lease):
    with _database(path, write=True) as db:
        _require(db.execute("UPDATE leases SET claimed=1 WHERE id=? AND claimed=0",
                            (lease,)).rowcount == 1)
        cfg = json.loads(db.execute("SELECT config FROM settings").fetchone()[0])
        binding = json.loads(db.execute("SELECT binding FROM leases WHERE id=?", (lease,)).fetchone()[0])
    retired = False
    try:
        (profile,) = [p for p in cfg["profiles"] if p["principal"] == binding["principal"]]
        retired = _serve(path, lease, binding, cfg, profile)
    finally:
        if not retired:
            with _database(path, write=True) as db:
                db.execute("UPDATE leases SET live=0 WHERE id=?", (lease,))


if __name__ == "__main__":
    _supervise(Path(sys.argv[1]), sys.argv[2])
