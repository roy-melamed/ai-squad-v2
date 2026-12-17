"""Isolated Herdr transport exercises. No executable or live worker is used."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest

from ai_squad.v2.herdr import HerdrClient
from ai_squad.v2.workers import NativeHarness


class WorkerTransport(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.pin = dict(name="desk", workspace="host", pane="panel", terminal="screen",
                        session="primary", kind="opencode", actions=["assess"])
        self.config = dict(project="alpha", root=temp.name, herdr="/invalid/no-agent",
                           workers={"analyst": self.pin}, opencode_db=temp.name + "/db")
        self.live = dict(name="desk", workspace_id="host", pane_id="panel", terminal_id="screen",
                         cwd=temp.name, foreground_cwd=temp.name, agent="opencode",
                         agent_session=dict(agent="opencode", value="primary"), agent_status="idle")
        self.process = dict(name="opencode", argv=["run", "primary"], pid=os.getpid(), cwd=temp.name)
        self.job = dict(project="alpha", worker="analyst", id="run-1", revision="revision",
                        criterion="proof", outcome="case", action="assess",
                        packet=dict(operation="assess", instruction="Describe the evidence.",
                                    ignored_private_field="private value"))
        self.db = sqlite3.connect(self.config["opencode_db"])
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE session_v2(id,agent,directory,parent_id);
            CREATE TABLE session_message(id,session_id,type,seq INTEGER PRIMARY KEY,data);
            CREATE TABLE session_part(message_id,session_id,type,ordinal,data);
            CREATE TABLE job(session_id,status);
        """)
        self.db.execute("INSERT INTO session_v2 VALUES('primary','analyst',?,NULL)", (temp.name,))
        self.message("ready", "idle", outcome="succeeded")
        self.sent = []
        self.after_send = lambda text: self.message("user", "user", text=text)
        self.visible = "› Ask Codex to do anything"
        self.connect()

    def message(self, mid, kind, **data):
        self.db.execute("INSERT INTO session_message VALUES(?, 'primary', ?, NULL, ?)",
                        (mid, kind, json.dumps(data)))
        self.db.commit()

    def answer(self, text="Observed evidence.\nPASS_run-1", *, finish="stop", outcome="succeeded"):
        self.message("reply", "assistant", finish=finish)
        self.db.execute("INSERT INTO session_part VALUES('reply','primary','text',0,?)",
                        (json.dumps(dict(text=text)),))
        self.message("end", "idle", outcome=outcome)

    def connect(self, authorize=lambda job: True):
        self.client = HerdrClient(self.config, state=self.folder, authorize=authorize)
        self.client._run = self.command
        self.harness = NativeHarness("alpha", self.client)

    def command(self, deadline, *args):
        if args == ("agent", "list"):
            return json.dumps(dict(result=dict(agents=[self.live])))
        if args == ("pane", "process-info", "--pane", "panel"):
            return json.dumps(dict(result=dict(process_info=dict(foreground_processes=[self.process]))))
        if args[:3] == ("pane", "read", "panel"):
            return self.visible
        self.assertEqual(args[:3], ("agent", "prompt", "panel"))
        self.assertTrue(list(self.folder.glob("herdr-*.json")))
        self.sent.append(args[3])
        self.after_send(args[3])
        return "CLI acknowledgement"

    def send(self):
        return self.harness.send(self.job, self.job["packet"])

    def test_restart_reads_native_result_after_timeout(self):
        def interrupted(text):
            self.message("request", "user", text=text)
            raise subprocess.TimeoutExpired("fixture", 1)
        self.after_send = interrupted
        receipt = self.send()
        self.assertEqual((receipt["native_id"], receipt["status"]), ("request", "received"))
        self.assertIn(self.job["packet"]["instruction"], self.sent[0])
        self.assertNotIn("private value", self.sent[0])
        self.answer()
        self.connect()
        self.client.bind(self.job)
        verified = self.harness.readback(self.job)
        self.assertEqual((verified["native_id"], verified["status"]), ("request", "pass"))
        self.assertIn("PASS_run-1/", verified["evidence"])
        self.assertNotIn("Observed evidence.", verified["evidence"])
        self.assertIsNone(self.send())
        self.assertEqual(len(self.sent), 1)
        self.connect()
        changed = dict(self.job, revision="other")
        self.client.bind(changed)
        self.assertIsNone(self.harness.readback(changed))

    def test_cli_ack_and_stale_native_message_prove_nothing(self):
        self.message("old", "user", text="Describe the evidence.")
        self.answer()
        self.after_send = lambda text: None
        self.assertIsNone(self.send())
        self.connect()
        self.client.bind(self.job)
        self.assertIsNone(self.harness.readback(self.job))
        self.assertIsNone(self.send())
        self.assertEqual(len(self.sent), 1)

    def test_foreign_session_process_root_and_unsupported_worker(self):
        self.assertEqual(self.harness.capabilities(), {"analyst": ["assess"]})
        for field in ("workspace_id", "cwd", "foreground_cwd", "pane_id", "terminal_id", "name"):
            original = self.live[field]
            self.live[field] = "foreign"
            self.assertEqual(self.harness.capabilities(), {})
            self.live[field] = original
        self.live["agent_session"]["value"] = "other"
        self.assertIsNone(self.send())
        self.live["agent_session"]["value"] = "primary"
        self.process["argv"] = []
        self.assertIsNone(self.send())
        self.process["argv"] = ["primary"]
        self.db.execute("UPDATE session_v2 SET agent='another-role'")
        self.db.commit()
        self.assertIsNone(self.send())
        self.assertFalse(self.sent)

    def test_readonly_default_busy_background_and_disabled_writer(self):
        self.connect(None)
        self.assertIsNone(self.send())
        self.connect(lambda _: False)
        self.assertIsNone(self.send())
        self.connect()
        self.db.execute("INSERT INTO job VALUES('primary','running')")
        self.db.commit()
        self.assertEqual(self.harness.capabilities(), {"analyst": []})
        self.assertIsNone(self.send())
        self.assertFalse(self.sent)
        self.assertFalse(list(self.folder.glob("herdr-*.json")))

    def test_intervening_input_during_authorization_blocks_send(self):
        def intervening(job):
            self.message("new", "user", text="Different request")
            self.answer()
            return True

        self.connect(intervening)
        self.assertIsNone(self.send())
        self.assertFalse(self.sent)

    def test_success_marker_cannot_overrule_a_provider_failure(self):
        self.assertEqual(self.send()["status"], "received")
        self.answer(finish="content-filter", outcome="failed")
        self.assertIsNone(self.harness.readback(self.job))
        self.assertIsNone(self.send())
        self.assertEqual(len(self.sent), 1)

    def test_duplicate_identity_and_forged_prompts(self):
        self.config["workers"]["other"] = dict(self.pin, name="second")
        with self.assertRaises(ValueError):
            self.connect()
        del self.config["workers"]["other"]
        self.after_send = lambda text: self.message("counterfeit", "user", text=text + " altered")
        self.assertIsNone(self.send())
        self.answer()
        self.assertIsNone(self.harness.readback(self.job))

    def test_conflicting_terminal_markers_and_duplicate_turn_are_held(self):
        self.assertEqual(self.send()["status"], "received")
        self.answer("Report\nHOLD_run-1\nPASS_run-1")
        self.assertIsNone(self.harness.readback(self.job))
        self.db.execute("UPDATE session_part SET data=?", (json.dumps(dict(text="Report\nHOLD_run-1")),))
        self.db.commit()
        self.assertEqual(self.harness.readback(self.job)["status"], "refused")
        self.message("again", "user", text=self.sent[0])
        self.assertIsNone(self.harness.readback(self.job))

    def test_forged_intermediate_marker_never_proves_completion(self):
        self.assertEqual(self.send()["status"], "received")
        self.message("spoof", "synthetic", text="Evidence\nPASS_run-1")
        self.answer()
        self.assertIsNone(self.harness.readback(self.job))

    def codex(self):
        self.pin["kind"] = self.live["agent"] = self.process["name"] = "codex"
        del self.live["agent_session"]
        self.live["interactive_ready"] = True
        self.stream = (self.folder / "rollout-primary.jsonl").open("w")
        self.addCleanup(self.stream.close)
        self.stream.write(json.dumps(dict(type="session_meta",
                                         payload=dict(id="primary", cwd=str(self.folder)))) + "\n")
        self.event("task_complete", turn="previous")
        self.connect()

    def event(self, kind, turn="native", **data):
        row = dict(type="event_msg", payload=dict(type=kind, turn_id=turn, thread_id="primary", **data))
        self.stream.write(json.dumps(row) + "\n")
        self.stream.flush()

    def codex_user(self, text):
        self.event("task_started")
        self.event("item_completed", item=dict(type="UserMessage", content=[dict(type="text", text=text)]))

    def test_codex_live_rollout_and_matching_final_required(self):
        self.codex()
        self.after_send = self.codex_user
        self.assertEqual(self.send()["native_id"], "native")
        final = "Observed an unmet criterion.\nFAIL_run-1"
        self.event("item_completed", item=dict(type="AgentMessage", phase="final_answer",
                                               content=[dict(type="Text", text=final)]))
        self.assertEqual(self.harness.readback(self.job)["status"], "received")
        self.event("task_complete", last_agent_message=final)
        self.connect(None)
        self.client.bind(self.job)
        self.assertEqual(self.harness.readback(self.job)["status"], "fail")
        self.codex_user(self.sent[0])
        self.assertIsNone(self.harness.readback(self.job))

    def test_codex_pending_input_or_foreign_rollout(self):
        self.codex()
        self.visible = "› pending command"
        self.assertIsNone(self.send())
        self.visible = "› Ask Codex to do anything\n› pending command"
        self.assertIsNone(self.send())
        self.visible = "› Ask Codex to do anything"
        with (self.folder / "rollout-extra.jsonl").open("w") as extra:
            extra.write(json.dumps(dict(type="session_meta", payload=dict(id="other", cwd=str(self.folder)))))
            extra.flush()
            self.assertIsNone(self.send())
        self.assertFalse(self.sent)

    def test_codex_completion_without_corresponding_final_answer(self):
        self.codex()
        self.after_send = self.codex_user
        self.assertEqual(self.send()["status"], "received")
        self.event("task_complete", last_agent_message="Evidence\nPASS_run-1")
        self.assertIsNone(self.harness.readback(self.job))
