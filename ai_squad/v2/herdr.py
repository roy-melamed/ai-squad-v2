"""Private Herdr client for NativeHarness. Discovery and readback never send.

The supervisor supplies its writer check and private project state directory.
Call bind(reservation) on restart before asking the harness for readback.
A native user turn proves delivery. Only a matching final answer proves a
worker response. Technical evidence and acceptance are separate checks.
"""
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import time


_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error,
           subprocess.SubprocessError, RecursionError)
_FIELDS = ("project", "id", "outcome", "criterion", "revision", "worker", "action")
_RESULTS = {"PASS": "pass", "FAIL": "fail", "HOLD": "refused"}


def _require(condition):
    if not condition:
        raise ValueError("unverified worker binding or native evidence")


def _json(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _digest(text):
    return sha256(text.encode()).hexdigest()


def _left(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("worker readback deadline")
    return remaining


def _prompt(job, nonce):
    metadata = {key: job[key] for key in _FIELDS}
    metadata.update(attempt=nonce, reservation_sha256=_digest(_json(job)))
    return ("Offline assessment only. Do not edit, delegate, spend, deploy or change any tracker.\n"
            + job["packet"]["instruction"] + "\n" + _json(metadata)
            + "\nReport evidence or the blocker. End your final answer with exactly one line: "
            + " or ".join(kind + "_" + job["id"] for kind in _RESULTS)
            + ". Use HOLD if blocked.")


def _rollout(proc, session, root):
    """The process may have changed threads after resume. Check its open files."""
    primary = set()
    for fd in (Path("/proc") / str(proc["pid"]) / "fd").iterdir():
        try:
            path = fd.readlink()
        except FileNotFoundError:
            continue
        if not (path.name.startswith("rollout-") and path.name.endswith(".jsonl")):
            continue
        with fd.open("rb") as source:
            meta = json.loads(source.readline())
            _require(meta["type"] == "session_meta")
            payload = meta["payload"]
            origin = payload.get("source")
            if isinstance(origin, dict) and "subagent" in origin:
                continue
            _require(payload["id"] == session and payload["cwd"] == root and path.samefile(fd))
            primary.add(path)
    (path,) = primary
    return path


def _codex(path, sid, root, cursor, prompt, deadline):
    with path.open("rb") as stream:
        meta = json.loads(stream.readline())
        _require(meta["type"] == "session_meta" and meta["payload"]["id"] == sid
                 and meta["payload"]["cwd"] == root)
        info = os.fstat(stream.fileno())
        mark = [info.st_dev, info.st_ino, info.st_size]
        if cursor is None:
            # The final lifecycle record is small. An unfamiliar tail stays busy.
            if info.st_size - stream.tell() > 131072:
                stream.seek(info.st_size - 131072)
                stream.readline()
            last = None
            for line in stream:
                event = json.loads(line)
                if event["type"] == "event_msg":
                    last = event["payload"]
            return mark, bool(last and last["type"] == "task_complete")
        _require(mark[:2] == cursor[:2] and stream.tell() <= cursor[2] <= mark[2])
        stream.seek(cursor[2])
        matches, final, completed, active = [], None, False, None
        for line in stream:
            _left(deadline)
            event = json.loads(line)
            if event["type"] != "event_msg":
                continue
            row = event["payload"]
            kind, turn = row["type"], row.get("turn_id")
            if kind == "task_started":
                _require(not matches or completed)
                active = turn
            if kind == "item_completed":
                item = row["item"]
                if item["type"] == "UserMessage":
                    message = "".join(p["text"] for p in item["content"] if p["type"] == "text")
                    if message == prompt:
                        _require(not matches and turn and turn == active and row["thread_id"] == sid
                                 and all(p["type"] == "text" for p in item["content"]))
                        matches.append(turn)
                    else:
                        _require(completed)
                if (matches and turn == matches[0] and item["type"] == "AgentMessage"
                        and item.get("phase") == "final_answer"):
                    _require(row["thread_id"] == sid and final is None and not completed)
                    final = "".join(p["text"] for p in item["content"] if p["type"] == "Text")
            if matches and turn == matches[0]:
                _require(kind not in ("turn_aborted", "error"))
                if kind == "task_complete":
                    _require(not completed and final and row["last_agent_message"] == final)
                    completed = True
        (turn,) = matches
        return turn, final if completed else None


def _opencode(path, sid, role, root, cursor, prompt, deadline):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=_left(deadline))) as db:
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        db.execute("BEGIN")
        _require(db.execute("SELECT agent,directory,parent_id FROM session_v2 WHERE id=?",
                            (sid,)).fetchone() == (role, root, None))
        if cursor is None:
            seq, kind, outcome = db.execute("""
                SELECT seq,type,json_extract(data,'$.outcome') FROM session_message
                WHERE session_id=? ORDER BY seq DESC LIMIT 1""", (sid,)).fetchone()
            busy = db.execute("""SELECT 1 FROM job WHERE session_id=?
                                 AND status IN ('queued','pending','running') LIMIT 1""", (sid,)).fetchone()
            return seq, kind == "idle" and outcome == "succeeded" and not busy
        rows = db.execute("""SELECT id,seq,type,json_extract(data,'$.text') FROM session_message
                            WHERE session_id=? AND seq>? AND type IN ('user','synthetic')
                            ORDER BY seq""", (sid, cursor)).fetchall()
        # Reject a foreign first turn, duplicate submissions and synthetic echoes.
        ((turn, start, origin, _),) = [r for r in rows if r[3] and r[3].rstrip() == prompt]
        _require(rows[0][0] == turn and origin == "user")
        answer = None
        for mid, kind, data in db.execute("""SELECT id,type,data FROM session_message
                WHERE session_id=? AND seq>? ORDER BY seq""", (sid, start)):
            _left(deadline)
            value = json.loads(data)
            _require(kind not in ("user", "synthetic") and not value.get("error"))
            if kind == "assistant":
                answer = mid, value.get("finish")
            if kind == "idle":
                _require(value["outcome"] == "succeeded" and answer and answer[1] == "stop")
                parts = db.execute("""SELECT json_extract(data,'$.text') FROM session_part
                    WHERE session_id=? AND message_id=? AND type='text' ORDER BY ordinal""",
                                   (sid, answer[0]))
                return turn, "".join(text for text, in parts)
        return turn, None


class HerdrClient:
    """No delivery authority is implied by a working transport or a private binding."""

    def __init__(self, config, *, authorize=None, state=None):
        self.config = deepcopy(config)
        self.project = config["project"]
        self.root = config["root"]
        self.workers = self.config["workers"]
        self.authorize = authorize
        self.state = Path(state) if state is not None else None
        self.jobs = {}
        _require(Path(config["herdr"]).is_absolute() and Path(self.root).is_absolute())
        for field in ("name", "pane", "terminal", "session"):
            identities = [w[field] for w in self.workers.values()]
            _require(all(identities) and len(set(identities)) == len(identities))

    def _run(self, deadline, *args):
        result = subprocess.run([self.config["herdr"], *args], capture_output=True, check=True,
                                text=True, timeout=_left(deadline), cwd=self.root)
        return result.stdout

    def _agents(self, deadline):
        return json.loads(self._run(deadline, "agent", "list"))["result"]["agents"]

    def _check(self, agents, role, deadline, cursor=None, prompt=None):
        pin = self.workers[role]
        sid, pane, kind = pin["session"], pin["pane"], pin["kind"]
        (live,) = [r for r in agents if r.get("pane_id") == pane or r.get("name") == pin["name"]
                   or r.get("terminal_id") == pin["terminal"]
                   or (r.get("agent_session") or {}).get("value") == sid]
        expected = dict(pane_id=pane, name=pin["name"], agent=kind, cwd=self.root,
                        foreground_cwd=self.root, workspace_id=pin["workspace"],
                        terminal_id=pin["terminal"])
        _require(all(live.get(k) == v for k, v in expected.items()))
        result = json.loads(self._run(deadline, "pane", "process-info", "--pane", pane))["result"]
        (proc,) = result["process_info"]["foreground_processes"]
        _require(proc["name"] == kind and proc["cwd"] == self.root
                 and isinstance(proc["argv"], list) and sid in proc["argv"])
        ready = live["agent_status"] in ("idle", "done") and not live.get("launch_pending")
        if kind == "codex":
            ready = ready and live.get("interactive_ready") is True
            path = _rollout(proc, sid, self.root)
            result = _codex(path, sid, self.root, cursor, prompt, deadline)
        else:
            _require(kind == "opencode" and live["agent_session"]["value"] == sid
                     and live["agent_session"]["agent"] == kind)
            result = _opencode(Path(self.config["opencode_db"]), sid, role, self.root,
                               cursor, prompt, deadline)
        if cursor is not None:
            return result
        return result[0], ready and result[1]

    def sessions(self, project, timeout):
        if project != self.project:
            return {}
        deadline = time.monotonic() + timeout
        agents = self._agents(deadline)
        found = {}
        for role, pin in self.workers.items():
            try:
                _, ready = self._check(agents, role, deadline)
                # Busy workers still support readback of their existing reservations.
                actions = ["assess"] if ready and "assess" in pin["actions"] else []
                found[role] = dict(session=pin["session"], actions=actions)
            except _ERRORS:
                continue
        return found

    def bind(self, reservation):
        job = deepcopy(reservation)
        packet = job["packet"]
        _require(job["project"] == self.project and job["action"] == packet["operation"] == "assess"
                 and job["worker"] in self.workers and "assess" in self.workers[job["worker"]]["actions"]
                 and all(isinstance(job[k], str) and job[k].isprintable() and job[k].strip()
                         and packet.get(k, job[k]) == job[k] for k in _FIELDS)
                 and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", job["id"]))
        instruction = packet["instruction"]
        _require(isinstance(instruction, str) and instruction.strip() and len(instruction) <= 8192
                 and all(ch == "\n" or ch.isprintable() for ch in instruction))
        _require(_json(self.jobs.setdefault(job["id"], job)) == _json(job))

    def _path(self, job):
        _require(self.state is not None)
        return self.state / ("herdr-" + _digest(_json([self.project, job["id"]])) + ".json")

    def _identity(self, job):
        return _digest(_json([self.root, self.config["herdr"], self.config.get("opencode_db"),
                              self.workers[job["worker"]], job]))

    def send(self, session, reservation, packet, timeout):
        self.bind(reservation)
        job = self.jobs[reservation["id"]]
        pin = self.workers[job["worker"]]
        _require(pin["session"] == session and _json(job["packet"]) == _json(packet)
                 and self.authorize is not None)
        deadline = time.monotonic() + timeout
        cursor, ready = self._check(self._agents(deadline), job["worker"], deadline)
        _require(ready and cursor is not None)
        _require(self.authorize(deepcopy(job)) is True)
        # Authorization may include remote checks. Refuse intervening input or
        # replacement of the worker while the supervisor was rechecking gates.
        current, ready = self._check(self._agents(deadline), job["worker"], deadline)
        _require(ready and cursor == current)
        if pin["kind"] == "codex":
            visible = self._run(deadline, "pane", "read", pin["pane"], "--source", "visible",
                                "--lines", "24", "--format", "text")
            rows = [line.strip() for line in visible.splitlines() if line.strip()]
            (blank,) = [i for i, line in enumerate(rows) if line == "› Ask Codex to do anything"]
            _require(all(line.startswith(("GPT-", "← for agents", "⚠")) for line in rows[blank + 1:]))
        record = dict(identity=self._identity(job), cursor=cursor, attempt=secrets.token_hex(16))
        path = self._path(job)
        with open(path, "x", opener=_private) as out:
            out.write(_json(record))
            out.flush()
            os.fsync(out.fileno())
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        prompt = _prompt(job, record["attempt"])
        try:
            self._run(deadline, "agent", "prompt", pin["pane"], prompt,
                      "--wait", "--until", "working", "--timeout", "10000")
        except _ERRORS:
            pass  # The CLI may have already delivered. Never resend.
        (event,) = self.events(session, job["id"], _left(deadline))
        return event

    def events(self, session, job_id, timeout):
        try:
            job = self.jobs[job_id]
            role = job["worker"]
            pin = self.workers[role]
            _require(pin["session"] == session)
            record = json.loads(self._path(job).read_text())
            _require(record["identity"] == self._identity(job) and record["cursor"] is not None
                     and re.fullmatch("[0-9a-f]{32}", record["attempt"]))
            prompt = _prompt(job, record["attempt"])
            deadline = time.monotonic() + timeout
            turn, final = self._check(self._agents(deadline), role, deadline, record["cursor"], prompt)
            status, evidence = "received", _digest(prompt)
            if final is not None:
                lines = final.strip().splitlines()
                markers = {result + "_" + job_id: state for result, state in _RESULTS.items()}
                _require(len(lines) > 1 and lines[-1] in markers
                         and not any(line.strip() in markers for line in lines[:-1]))
                status = markers[lines[-1]]
                evidence = lines[-1] + "/" + _digest(final)
            receipt = dict(job, native_id=turn, status=status,
                           evidence=f"{pin['kind']}://{session}/{turn}/{evidence}")
            return [dict(session=session, receipt=receipt)]
        except _ERRORS:
            return []


def _private(path, flags):
    return os.open(path, flags, 0o600)
