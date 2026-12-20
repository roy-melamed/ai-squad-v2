"""Small, read-back-first Jira operations for dedicated delivery epics."""
from hashlib import sha256
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import re
import secrets

from .delivery_jira import _body
from .dispatch import digest
from .service import private, require


class Board:
    """Call under the exclusive project writer lock. Never replay an uncertain write."""

    def __init__(self, tracker, directory, fence, *, preview=False):
        tracker.reader._verify()
        self.preview, self.operations, self.version = preview, [], None
        if not preview:
            tracker._permissions()
            require(tracker.writer is not None, "dedicated writer required")
        self.c, self.read, self.write = tracker.config, tracker.reader, tracker.writer
        self.directory, self.fence = Path(directory), fence
        self.writes = 0
        if preview and not self.directory.exists():
            return
        if not preview:
            self.directory.mkdir(mode=0o700, exist_ok=True)
        require(self.directory.resolve() == self.directory and self.directory.stat().st_uid == os.getuid()
                and not self.directory.stat().st_mode & 0o077, "private epic journal required")

    def send(self, operation, method, path, data, filename=None):
        if self.preview:
            self.operations.append(operation)
            return
        token = digest([self.c["site"], self.c["project_id"], self.version, operation])
        headers = {"Authorization": self.write.auth, "Content-Type": "application/json"}
        if filename:
            boundary = secrets.token_hex(24)
            headers.update({"X-Atlassian-Token": "no-check",
                            "Content-Type": "multipart/form-data; boundary=" + boundary})
            body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                    f'filename="{filename}"\r\nContent-Type: image/png\r\n\r\n').encode()
            body += data + f"\r\n--{boundary}--\r\n".encode()
        else:
            body = json.dumps(data).encode()
        require(self.fence(), "epic authority changed")
        reservation = self.directory / token
        with reservation.open("x") as stream:
            stream.write(digest([method, path, sha256(body).hexdigest()]))
            stream.flush()
            os.fsync(stream.fileno())
        fd = os.open(self.directory, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        self.writes += 1
        client = HTTPSConnection("api.atlassian.com", timeout=20)
        try:
            client.request(method, f"/ex/jira/{self.write.cloud}/rest/api/3/{path}", body, headers)
            response = client.getresponse()
            raw = response.read()
            require(response.status in (200, 201, 204), f"Jira {method} returned {response.status}")
            return json.loads(raw) if raw else {}
        finally:
            client.close()

    def fields(self, key, identity):
        require(re.fullmatch(re.escape(self.c["project"]) + r"-[1-9]\d*", key), "foreign issue")
        names = "status,assignee,labels,parent,project,issuetype,summary,description,attachment,updated"
        row = self.read._api("issue/" + key, fields=names + ("," + self.c["field"] if self.c["field"] else ""))
        require(row["key"] == key and row["id"] == identity, "issue identity changed")
        self.read._project(row["fields"]["project"])
        return row["fields"]

    def confirm_owner(self, fields, role):
        account = self.c["human"] if role == self.c["roles"][self.c["human"]] else self.c["agents"]
        require(self.read._owner(fields) == role and fields["assignee"]["accountId"] == account
                and fields["assignee"]["active"], "owner changed")

    def members(self, epic):
        rows, cursor, seen = {}, {}, set()
        while True:
            page = self.read._api("search/jql", jql=f'parent = "{epic}"',
                                  fields="parent", maxResults=100, **cursor)
            for issue in page["issues"]:
                require(issue["key"] not in rows and issue["fields"]["parent"]["key"] == epic,
                        "ambiguous epic membership")
                rows[issue["key"]] = issue["id"]
            token = page.get("nextPageToken")
            if not token:
                require(page.get("isLast") is True, "incomplete epic membership")
                return rows
            require(token not in seen, "repeated Jira page")
            seen.add(token)
            cursor = {"nextPageToken": token}

    def attach(self, key, identity, image, *, existing=False):
        checksum = sha256(image).hexdigest()
        name = f"browser-{checksum[:16]}.png"

        def saved():
            files = [a for a in self.fields(key, identity)["attachment"] if a["filename"] == name]
            if not files:
                return False
            require(len(files) == 1 and files[0]["author"]["accountId"] == self.c["agents"]
                    and files[0]["size"] == len(image) and files[0]["mimeType"] == "image/png",
                    "unexpected attachment")
            attachment = files[0]["id"]
            require(attachment.isdigit(), "invalid attachment")
            client = HTTPSConnection("api.atlassian.com", timeout=20)
            try:
                client.request("GET", f"/ex/jira/{self.read.cloud}/rest/api/3/attachment/content/"
                               + attachment + "?redirect=false", headers={"Authorization": self.read.auth})
                response = client.getresponse()
                require(response.status == 200 and response.read(len(image) + 1) == image,
                        "attachment readback failed")
            finally:
                client.close()
            return True

        if not saved():
            require(not existing, "missing reviewed screenshot")
            self.send([identity, "image", checksum], "POST", f"issue/{key}/attachments", image, name)
            require(self.preview or saved(), "attachment pending")
        return name

    def technical_owner(self, fields):
        role = self.read._owner(fields)
        require(role in self.c["owners"] and role != self.c["roles"][self.c["human"]],
                "technical owner required")
        self.confirm_owner(fields, role)
        return role

    def move(self, key, identity, *, target, role, allowed, parent=None):
        c = self.c
        fields = self.fields(key, identity)
        status = fields["status"]["id"]
        account = c["human"] if role == c["roles"][c["human"]] else c["agents"]
        require(status in allowed and status not in c["human_only"] and target not in c["human_only"] and (fields["assignee"] or {}).get("accountId") in
                (c["agents"], c["human"]), "unexpected owner or workflow state")
        change, update = {}, {}
        current = self.read._owner(fields)
        require(current in c["owners"], "unknown owner")
        if current != role:
            if c["field"]:
                change[c["field"]] = {"id": c["owners"][role]}
            else:
                update["labels"] = [{"remove": c["owners"][current]}, {"add": c["owners"][role]}]
        if fields["assignee"]["accountId"] != account:
            change["assignee"] = {"accountId": account}
        if parent:
            require(fields["parent"]["key"] == parent and self.technical_owner(fields) == role,
                    "unexpected epic or child owner")
        if change or update:
            self.send([identity, "edit", target, role, parent], "PUT", "issue/" + key,
                      {"fields": change, "update": update})
            fields = self.fields(key, identity)
        if not self.preview:
            self.confirm_owner(fields, role)
        if status != target:
            require(fields["status"]["id"] == status, "status changed during edit")
            path = f"issue/{key}/transitions"
            options = [t for t in self.read._api(path)["transitions"] if t["to"]["id"] == target]
            require(len(options) == 1 and options[0]["to"]["name"] ==
                    {**c["active"], **c["excluded"]}[target], "missing or ambiguous transition")
            category = "done" if target in c["excluded"] else "indeterminate"
            require(options[0]["to"]["statusCategory"]["key"] == category, "wrong transition category")
            self.send([identity, "transition", status, target], "POST", path,
                      {"transition": {"id": options[0]["id"]}})
            fields = self.fields(key, identity)
        if self.preview:
            return
        require(fields["status"]["id"] == target and self.read._owner(fields) == role
                and fields["assignee"]["accountId"] == account and fields["assignee"]["active"]
                and (not parent or fields["parent"]["key"] == parent), "move not confirmed")

    def cycle(self, key, identity, fields, agent, known):
        """Advance only after a reserved withdrawal and a fresh native readback."""
        path = self.directory / (digest([self.c["project_id"], key]) + ".cycle")
        cycle = private(path) if path.exists() else "initial"
        if not known:
            return cycle
        progress = self.c["states"]["investigation"]
        review = self.c["states"]["acceptance"]
        withdrawal = digest(["withdraw", cycle, known["token"]])
        operation = [identity, "transition", review, progress]
        reservation = self.directory / digest([self.c["site"], self.c["project_id"], withdrawal, operation])
        if fields["status"]["id"] != progress or not reservation.exists():
            return cycle
        self.confirm_owner(fields, agent)
        require(known["description"] == digest(fields["description"]), "changed withdrawal")
        if not self.preview:
            tmp = self.directory / secrets.token_hex(16)
            with tmp.open("x") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(withdrawal, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
        return withdrawal

    def latest(self, key):
        path = self.directory / (digest([self.c["project_id"], key]) + ".active")
        if path.exists():
            token = private(path)
            require(re.fullmatch("[0-9a-f]{64}", token), "invalid review receipt")
            receipt = private(self.directory / (token + ".proof"))
            require(receipt["key"] == key and receipt["token"] == token, "foreign review")
            return receipt
        return None

    def record(self, key, token, proofs, terminal, description):
        record = dict(key=key, token=token, proofs=proofs, description=description)
        if terminal:
            require(self.latest(key) == record, "unbound prior review")
            return
        if self.preview:
            return
        path = self.directory / (token + ".proof")
        if not path.exists():
            with path.open("x") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(record, stream)
                stream.flush()
                os.fsync(stream.fileno())
        require(private(path) == record, "changed epic receipt")
        tmp = self.directory / secrets.token_hex(16)
        with tmp.open("x") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(token, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, self.directory / (digest([self.c["project_id"], key]) + ".active"))

    def evidence(self, key, identity, lines, *, previous=None, existing=False):
        body = _body("\n".join(lines))
        current = self.fields(key, identity)["description"]
        if current != body:
            require(not existing, "changed evidence in review")
            require(not current or digest(current) == previous, "preserve existing epic description")
            self.send([identity, "evidence", digest(body)], "PUT", "issue/" + key,
                      {"fields": {"description": body}})
            require(self.preview or self.fields(key, identity)["description"] == body,
                    "unconfirmed epic evidence")
        return digest(body)
