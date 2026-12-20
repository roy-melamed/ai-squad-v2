"""Owner-only terminal conversations. A queue entry changes ordering, never authority."""
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile

from .dispatch import digest
from .service import private, require, ownership


HELP = ("/status   /project KEY   /models   /model NAME   /history   /queue KEY-123   /quit\n"
        "Ask about the project or describe a change. Use /queue for enrolled work only.")
RULES = """You are a project planning and status assistant. Use only the supplied project.
The snapshot is the latest observation. State its timestamp on status requests.
A hold is not active work. Do not invent activity. You cannot execute actions.
Only the owner can use /queue on an enrolled child to request scheduled reconciliation.
For changes use grill-me (grilling). Reuse settled decisions. Ask the entire current round
of unresolved product questions together, numbered, with one recommendation each.
Ask dependent questions after answers. Keep design and acceptance criteria internally.
Never request a document vote. Human review is once per epic. Explain any new enrollment
needed. Never solicit credentials or claim to grant access, spending, release or cutover."""


def scope(binding):
    engine = binding["engine"]
    return digest([engine[k] for k in ("project", "repository", "generation", "approval", "human")])


def database(root):
    base = root / "conversation"
    base.mkdir(mode=0o700, exist_ok=True)
    st = base.lstat()
    require(base.resolve() == base and stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()
            and not st.st_mode & 0o077, "private conversation directory required")
    path = base / "sessions.sqlite3"
    require(not path.is_symlink(), "unsafe conversation database")
    db = sqlite3.connect(path, timeout=1, isolation_level=None)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS messages(scope TEXT, model TEXT, role TEXT, body TEXT);
        CREATE TABLE IF NOT EXISTS requests(id INTEGER PRIMARY KEY, scope TEXT, ticket TEXT,
                                            route TEXT, result TEXT);
        CREATE UNIQUE INDEX IF NOT EXISTS pending ON requests(scope,ticket) WHERE result IS NULL;
        CREATE TABLE IF NOT EXISTS snapshots(scope TEXT PRIMARY KEY, body TEXT);
    """)
    return db


def pending(root, binding):
    if not (root / "conversation").exists():
        return {}
    with closing(database(root)) as db:
        rows = db.execute("SELECT id,ticket,route FROM requests WHERE scope=? AND result IS NULL ORDER BY id",
                          (scope(binding),))
        return {ticket: index for index, ticket, pin in rows if pin == digest(binding["jira"]["routes"].get(ticket))}


def publish(root, binding, queued, report, gates):
    if not (root / "conversation").exists():
        return
    key = scope(binding)
    states = {name: [v["state"], v["next_action"]] for name, v in report["outcomes"].items()}
    record = dict(utc=datetime.now(timezone.utc).isoformat(timespec="seconds"), tickets=states,
                  epics=gates, errors=len(report["errors"]))
    with closing(database(root)) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR REPLACE INTO snapshots VALUES(?,?)", (key, json.dumps(record)))
        for name, index in queued.items():
            if name in states and not report["errors"]:
                db.execute("UPDATE requests SET result=? WHERE id=? AND scope=? AND ticket=? AND result IS NULL",
                           (json.dumps(states[name]), index, key, name))
        db.commit()


def ask(adapter, context):
    data = json.dumps(dict(instructions=RULES, **context), ensure_ascii=False).encode()
    require(len(data) < 128000, "context too large")
    if adapter["type"] == "command":
        argv = adapter["argv"]
        require(isinstance(argv, list) and all(isinstance(x, str) for x in argv)
                and Path(argv[0]).is_absolute(), "invalid command")
        with tempfile.TemporaryDirectory() as work:
            result = subprocess.run(argv, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    cwd=work, env={"HOME": work, "PATH": os.defpath},
                                    timeout=150, check=True)
            raw = result.stdout
    elif adapter["type"] == "http":
        # No redirects, credentials, proxy or conversation-controlled destination.
        with closing(HTTPConnection("127.0.0.1", adapter["port"], timeout=150)) as client:
            client.request("POST", "/chat", data, {"Content-Type": "application/json"})
            response = client.getresponse()
            require(response.status == 200, "chat unavailable")
            raw = response.read(65537)
    else:
        raise ValueError("unknown adapter")
    require(0 < len(raw) <= 65536, "invalid response size")
    reply = json.loads(raw)["reply"]
    require(isinstance(reply, str) and 0 < len(reply.strip()) <= 8000, "invalid response")
    return reply


def exchange(root, project, model, text):
    projects = private(root / "delivery-registry.json")["projects"]
    require(project in projects and re.fullmatch("[A-Z][A-Z0-9]*", project), "unknown project")
    binding = projects[project]
    engine = binding["engine"]
    require(project == engine["project"] and 0 < len(text) <= 4000, "invalid message")
    key = scope(binding)
    config = private(root / "chat.json")
    options = config["projects"].get(project, config.get("default"))
    if not options:
        raise ValueError("configure a project model")
    model = model or options["default"]
    require(model in options["models"], "unknown model")
    if text == "/models":
        return ", ".join(options["models"]) + " (using " + model + ")"
    with closing(database(root)) as db:
        current = db.execute("SELECT body FROM snapshots WHERE scope=?", (key,)).fetchone()
        snapshot = json.loads(current[0]) if current else None
        if text == "/status":
            if not snapshot:
                return "Awaiting first scheduled scan."
            lines = [project + " · " + snapshot["utc"] + " · errors " + str(snapshot["errors"])]
            lines += [k + " · " + " · ".join(v) for k, v in snapshot["tickets"].items()]
            lines += [k + " · " + str(v) for k, v in snapshot["epics"].items()]
            for ticket, result, pin in db.execute(
                    "SELECT ticket,result,route FROM requests WHERE scope=? ORDER BY id DESC LIMIT 5", (key,)):
                if not result and pin != digest(binding["jira"]["routes"].get(ticket)):
                    lines.append(ticket + " · route changed, request superseded")
                else:
                    lines.append(ticket + (" queued" if not result else " · " + json.loads(result)[0]))
            return "\n".join(lines)
        if text.startswith("/queue "):
            ticket = text[7:].strip()
            route = binding["jira"]["routes"].get(ticket)
            if (not re.fullmatch(project + "-[1-9][0-9]*", ticket) or not route or
                    route["authorized"] is not True or ticket in binding["holds"]):
                return "Outside enrolled work or held. Nothing queued."
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE requests SET result=? WHERE scope=? AND ticket=? AND route<>? AND result IS NULL",
                       (json.dumps(["superseded"]), key, ticket, digest(route)))
            cursor = db.execute("INSERT OR IGNORE INTO requests(scope,ticket,route) VALUES(?,?,?)",
                                (key, ticket, digest(route)))
            db.commit()
            return ticket + (" queued for the next scheduled check." if cursor.rowcount else " already queued.")
        history = list(db.execute("SELECT role,body FROM messages WHERE scope=? AND model=? ORDER BY rowid DESC LIMIT 12",
                                  (key, model)))[::-1]
        if text == "/history":
            return "\n".join(role + " · " + body for role, body in history) or "No conversation yet."
        if text.startswith("/"):
            return HELP
        reply = ask(options["models"][model], dict(project=project, repository=engine["repository"],
                                                    snapshot=snapshot, history=history, message=text))
        db.execute("BEGIN IMMEDIATE")
        db.executemany("INSERT INTO messages VALUES(?,?,?,?)", [(key, model, "owner", text),
                                                                 (key, model, "assistant", reply)])
        db.commit()
        return reply


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(10)
        _, uid, _ = struct.unpack("3i", self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != os.getuid():
            return
        try:
            project, model, text = json.loads(self.rfile.readline(32768))
            answer = exchange(self.server.root, project, model, text)
        except Exception as exc:
            answer = "Request failed (" + type(exc).__name__ + "). Check project, model and service settings."
        self.wfile.write(json.dumps(answer).encode() + b"\n")


def request(root, project, model, text):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(165)
        client.connect(str(root / "chat.sock"))
        client.sendall(json.dumps([project, model, text]).encode() + b"\n")
        with client.makefile("rb") as stream:
            result = json.loads(stream.readline())
        return "".join(c for c in result if c.isprintable() or c == "\n")


def main():
    os.umask(0o077)
    root = Path(sys.argv[2]).resolve(strict=True)
    with closing(database(root)):
        pass
    if sys.argv[1] == "serve":
        with ownership(root, "chat.lock"):
            path = root / "chat.sock"
            if path.exists():
                require(stat.S_ISSOCK(path.lstat().st_mode), "unexpected socket path")
                path.unlink()
            with socketserver.UnixStreamServer(str(path), Handler) as server:
                server.root = root
                server.serve_forever()
    elif sys.argv[1] == "chat":
        projects = list(private(root / "delivery-registry.json")["projects"])
        project = sys.argv[3] if len(sys.argv) > 3 else projects[0]
        require(project in projects, "unknown project")
        model = ""
        print("Squad · " + " / ".join(projects) + "\n" + HELP)
        print(request(root, project, model, "/status"))
        while True:
            try:
                text = input(project + "> ").strip()
            except (EOFError, KeyboardInterrupt):
                return
            if text == "/quit":
                return
            if text.startswith("/project "):
                if text[9:] not in projects:
                    print("Choose " + " / ".join(projects))
                    continue
                project, model, text = text[9:], "", "/status"
            elif text.startswith("/model "):
                selection = text[7:]
                answer = request(root, project, selection, "/models")
                if not answer.startswith("Request failed"):
                    model = selection
                print(answer)
                continue
            if text:
                print(request(root, project, model, text))


if __name__ == "__main__":
    main()
