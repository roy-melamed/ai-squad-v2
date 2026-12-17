import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_squad.v2 import service
from ai_squad.v2.broker import run_cycle
from ai_squad.v2.handoff import inspect_queue
from ai_squad.v2.live_ledger import Ledger


class Service(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / "P"
        self.project.mkdir(mode=0o700)
        self.config = {"policy": {"project": "P"}, "checkpoint": "3" * 64, "interlock": {}}
        self.grant = dict(project="P", revision="9" * 40, decision="8" * 64, evidence="7" * 64,
                          checkpoint=self.config["checkpoint"], package=service.package_id(),
                          binding=service.digest(self.config))

    def grant_file(self, **extra):
        file = self.project / "authorization.json"
        file.write_text(json.dumps(dict(self.grant, **extra)))
        file.chmod(0o600)
        return file

    def test_rollback_cannot_overlap_and_keeps_receipts(self):
        ledger = Ledger(self.project, "P")
        job = dict(id="run", project="P", outcome="P-1", criterion="rule", revision="1",
                   action="assess", worker="desk", packet={})
        self.assertTrue(ledger.reserve(job))
        with service.ownership(self.project, "writer.lock"):
            with self.assertRaises(BlockingIOError):
                with service.ownership(self.project, "writer.lock"):
                    self.fail()
        self.grant_file()
        with patch.object(service, "checked", return_value=dict(self.grant, exclusive=True)), \
                patch.object(service, "journal"):
            self.assertEqual(service.admission(self.config, self.project), self.grant)
            for root in (self.root, self.project):
                (root / "stop").touch()
                with self.assertRaises(ValueError):
                    service.admission(self.config, self.project)
                (root / "stop").unlink()
        with service.ownership(self.project, "writer.lock"):
            resumed = Ledger(self.project, "P", existing=True)
            self.assertFalse(resumed.reserve(job))
            self.assertEqual(resumed.pending(), [job])

    def test_foreign_stale_and_missing_grants_and_legacy_restart(self):
        with self.assertRaises(FileNotFoundError):
            service.admission(self.config, self.project)
        with patch.object(service, "checked", return_value=dict(self.grant, exclusive=False)):
            self.grant_file()
            with self.assertRaises(ValueError):
                service.admission(self.config, self.project)
        with patch.object(service, "checked", return_value=dict(self.grant, exclusive=True)):
            for field in self.grant:
                self.grant_file(**{field: "changed"})
                with self.assertRaises(ValueError):
                    service.admission(self.config, self.project)
            self.grant_file().chmod(0o644)
            with self.assertRaises(ValueError):
                service.admission(self.config, self.project)

    def test_zero_length_and_missing_ledger_cannot_rearm(self):
        with self.assertRaises(FileNotFoundError):
            Ledger(self.project, "P", existing=True)
        ledger = Ledger(self.project, "P")
        ledger.path.write_bytes(b"")
        with self.assertRaises(ValueError):
            Ledger(self.project, "P", existing=True)
        self.assertEqual(ledger.path.stat().st_size, 0)

    def test_scan_drains_all_projects_on_outage_and_full_capacity(self):
        def visit(k, slots):
            if k == "A":
                raise TimeoutError
            return dict(project=k, sent=bool(slots))
        one = run_cycle(self.root, ["A","B","C"], visit, drain=True)
        self.assertEqual(one["errors"], {"A": "TimeoutError"})
        self.assertTrue(one["reports"]["B"]["sent"])
        self.assertFalse(one["reports"]["C"]["sent"])
        two = run_cycle(self.root, ["A","B","C"], visit, drain=True)
        self.assertTrue(two["reports"]["C"]["sent"])
        self.assertEqual(two["order"], ["C", "A", "B"])

    def test_report_only_changed_findings(self):
        for new in (True, False):
            report = dict(decisions={"P-1": "unmapped status"})
            service.record_changes(self.project, report)
            self.assertEqual(bool(report["decisions"]), new)

    def test_only_scan_nonce_is_ignored(self):
        path = self.root / "queue"
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE metadata(key,value);
            CREATE TABLE operations(id,state,body,receipt,result);
            CREATE TABLE changes(event,item,pending);
            CREATE TABLE revisions(item,revision);
            CREATE TABLE findings(subject,reason);
            INSERT INTO metadata VALUES ('project','{"project":"P"}');
            INSERT INTO metadata VALUES ('cursor','{}');
        """)
        def probe(letter, rows):
            cursor = {"format":"ai-squad-monitor-v1", "generation":letter * 32, "rows":rows}
            db.execute("UPDATE metadata SET value=? WHERE key='cursor'", (json.dumps(cursor),))
            db.commit()
            return inspect_queue(path)
        before, after = probe("a", {}), probe("b", {})
        self.assertNotEqual(before["raw"], after["raw"])
        self.assertEqual(before["checkpoint"], after["checkpoint"])
        self.assertNotEqual(before["checkpoint"], probe("z", {})["checkpoint"])
        self.assertNotEqual(before["checkpoint"], probe("b", {"P-1":"new"})["checkpoint"])
        db.execute("INSERT INTO revisions VALUES ('P-1','modified')")
        self.assertNotEqual(before["checkpoint"], probe("b", {})["checkpoint"])
