"""The booking fixture can run only these two built-in programs, with no network."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

from .approval import approval, simulated_records
from .core import Store, make_config, scan_once
from .jira import JiraTracker, default_layout
from .learning import Archive, fingerprint
from .pilot import BROKEN, CORRECT, EXPECTED, _digest, _experiment, _review


class RecordedPlanner:
    """Recorded, zero-cost proposals for the local example."""

    def propose(self, context, limit):
        return [
            dict(id=fingerprint(gap), outcome=gap["outcome"], criterion=gap["criterion"],
                 action=gap["action"], revision=gap["revision"], cost=0,
                 information="Determine whether the last seat can be double-booked",
                 stop="One synchronized pair of requests or one review")
            for gap in context["gaps"][:limit]
        ]


class BookingHarness:
    def __init__(self, folder):
        self.path = folder / "workers.sqlite"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS receipts (id TEXT PRIMARY KEY, body TEXT)")

    def capabilities(self):
        return {"observer": ["check"], "author": ["repair"], "independent": ["review"],
                "verification": ["retest"]}

    def readback(self, reservation):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT body FROM receipts WHERE id=?", (reservation["id"],)).fetchone()
            return json.loads(row[0]) if row else None

    def send(self, reservation, packet):
        if self.readback(reservation):
            return self.readback(reservation)
        action = packet["operation"]
        if (packet["expected"] != EXPECTED or action not in self.capabilities()[reservation["worker"]]
                or packet != reservation["packet"]):
            raise ValueError("unexpected fixture assignment")
        source = {_digest(s): s for s in (BROKEN, CORRECT)}[reservation["revision"]]
        if action == "repair":
            source = CORRECT
        if action == "review":
            result = {"guard_and_update_inside_lock": _review(source)}
            passed = all(result.values())
        else:
            result = _experiment(source)
            passed = result == {"granted": 1, "remaining": 0}
        candidate = _digest(source)
        receipt = dict(reservation, native_id=reservation["id"], status="pass" if passed else "fail",
                       evidence=f"fixture://{candidate}/{action}/{fingerprint(result)}",
                       candidate=candidate, result=result)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO receipts VALUES (?, ?)", (reservation["id"], json.dumps(receipt)))
        return receipt


def initialize(root, project, correct=False):
    folder = Path(root).resolve() / ".squad-v2"
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    config = make_config(project)
    config.update(board=default_layout(), automation_identity="automation")
    config["capacity"]["slots"] = 1
    config["identity"]["root"] = str(folder)
    outcome, = config["outcomes"]
    outcome["revision"] = _digest(CORRECT if correct else BROKEN)
    outcome["criteria"][0]["expected"] = EXPECTED
    doc = {"fixture": True, "project": project, "outcomes": [outcome]}
    config["revision"] = config["approval"]["revision"] = fingerprint(doc)
    archive = Archive(folder / "archive.sqlite")
    document = archive.put("approved-fixture", doc)
    (folder / "specification.json").write_text(json.dumps(doc, indent=2), encoding="utf8")
    config["document"] = document
    config["example_approval"] = simulated_records(doc)
    (folder / "config.json").write_text(json.dumps(config, indent=2), encoding="utf8")
    return {"config": str(folder / "config.json"), "project": project, "fixture": True}


class Project:
    def __init__(self, config_file):
        path = Path(config_file).resolve(strict=True)
        self.folder = path.parent
        self.config = config = json.loads(path.read_text(encoding="utf8"))
        self.project = config["project"]
        if config["mode"] != "fixture" or config["identity"]["root"] != str(self.folder):
            raise ValueError("fixture workspace mismatch")
        self.archive = Archive(self.folder / "archive.sqlite")
        current = json.loads((self.folder / "specification.json").read_text(encoding="utf8"))
        if (self.archive.get(config["document"]) != current or fingerprint(current) != config["revision"]
                or current != dict(fixture=True, project=self.project, outcomes=config["outcomes"])):
            raise ValueError("fixture specification changed")
        config["approval"] = approval(current, *config["example_approval"],
                                       owner=config["human"], recorder="recorder")
        self.store = Store(self.folder / "state.sqlite", self.project)

    def tracker(self):
        c = self.config
        return JiraTracker(self.folder / "tracker.sqlite", self.project, c["human"],
                           c["automation_identity"], layout=c["board"], identity=c["identity"])

    def scan(self):
        tracker = self.tracker()
        report = scan_once(self.config, self.store, BookingHarness(self.folder),
                           RecordedPlanner(), tracker, time.time)
        lessons = []
        for key in report.get("outcomes", {}):
            for criterion in self.store.evidence(key)["criteria"].values():
                for receipt in criterion["history"]:
                    if receipt["status"] == "fail":
                        lesson = dict(expected=criterion["spec"]["expected"], observed=receipt["result"],
                                      evidence=receipt["evidence"],
                                      change="Test overlapping requests and keep the last-seat regression.")
                        lessons.append(self.archive.put("lesson", lesson, [self.config["document"]]))
        return dict(report, lessons=lessons)
