from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest

from ai_squad.__main__ import main
from ai_squad.v2.approval import approval, simulated_records
from ai_squad.v2.fixture import Project


class CliTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def invoke(self, *args):
        out = StringIO()
        with redirect_stdout(out), patch("sys.argv", ["tool", "--root", str(self.root), "v2", *args]):
            self.assertEqual(main(), 0, out.getvalue())
        return json.loads(out.getvalue())

    def test_persistent_correction_evidence_and_reply(self):
        cfg = self.invoke("init", "--project", "example")["config"]
        for phase in ("repair", "review", "retest", "passed"):
            result = self.invoke("scan")
            self.assertEqual(result["outcomes"]["seat"]["criteria"]["seat-limit"], phase)
            self.assertEqual(self.invoke("replay", "--scan", result["scan_id"]), result["selection"])
        self.assertEqual(self.invoke("lesson", "--id", result["lessons"][0])["observed"]["granted"], 2)
        card = self.invoke("board")["cards"]["seat"]
        self.assertEqual(card["owner"], "owner")
        self.invoke("reply", "--decision", "accept", "--revision", card["revision"],
                    "--outcome", "seat", "--question", card["question"]["id"])
        self.assertTrue(self.invoke("scan")["outcomes"]["seat"]["accepted"])
        self.assertEqual(self.invoke("scan")["sent"], [])
        self.assertTrue(self.invoke("evidence", "--outcome", "seat")["accepted"])
        (Path(cfg).parent / "specification.json").write_text("{}", encoding="utf8")
        with self.assertRaises(ValueError):
            Project(cfg)

    def test_bound_approval_only(self):
        doc = {"fixture": True, "project": "demo"}
        for bad in (dict(channel="tracker"), dict(message="approve scope"),
                    dict(affirmative_verified=False), dict(review="other"), dict(author="recorder")):
            presentation, decision, record = simulated_records(doc)
            decision.update(bad)
            from ai_squad.v2.learning import fingerprint
            record["decision"] = fingerprint(decision)
            with self.assertRaises(ValueError):
                approval(doc, presentation, decision, record, owner="owner", recorder="recorder")
