"""Adapter protocol tests with recorded data, local HTTP and a real child process."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import sleep
import unittest
from unittest.mock import Mock, patch

from ai_squad.models import Refused
from ai_squad.v2 import Store, make_config, scan_once
from ai_squad.v2.workers import FixtureModel, NativeHarness, SubprocessHarness, make_harness, make_model


# A separate process per packet. Simulate an interrupted reply after durable completion.
CHILD = """
import json, os, pathlib, sys, time
assert 'AI_SQUAD_API_KEY' not in os.environ
msg = json.load(sys.stdin)
project = msg['project']
path = pathlib.Path(__file__).with_name(project + '.json')
if msg['op'] == 'capabilities':
    print(json.dumps(dict(project=project, capabilities={'a':['check']})))
    sys.exit()
r = msg['reservation']
assert msg['job'] == r['id'] and project == r['project']
if msg['op'] == 'send':
    assert msg['packet'] == r['packet']
    with path.open('x') as f:
        json.dump(dict(r, status='pass', evidence='fixture://proof', native_id='child'), f)
    if r['id'] == 'slow':
        time.sleep(5)
reply = dict(project=project, job=r['id'], receipt=json.loads(path.read_text()))
print(json.dumps(reply))
"""


def reserve(project, job="1"):
    return dict(id=job, project=project, outcome="1", criterion="limit", revision="sha",
                worker="a", action="check", packet={"operation": "check", "workspace": project})


class Client:
    session = "first"
    calls = 0

    def sessions(self, project, timeout):
        return {"a": {"session": self.session, "actions": ["check"]}}

    def send(self, session, reservation, packet, timeout):
        self.calls += 1
        self.event = {"session": session, "receipt": dict(
            reservation, native_id="native", status="received", evidence="fixture://ack")}
        self.batch = [self.event]
        return self.event

    def events(self, session, job, timeout):
        return self.batch


class HarnessTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "worker.py"
        self.path.write_text(CHILD)
        self.command = [sys.executable, str(self.path)]
        self.r = reserve("alpha")
        self.client = Client()
        self.native = NativeHarness("alpha", self.client)

    def test_timeout_recovers_by_readback_without_another_send(self):
        r = reserve("alpha", "slow")
        with patch.dict(os.environ, {"AI_SQUAD_API_KEY": "private"}):
            first = SubprocessHarness("alpha", self.command, timeout=0.5)
            self.assertEqual(first.capabilities(), {"a": ["check"]})
            self.assertIsNone(first.send(r, r["packet"]))
            restart = SubprocessHarness("alpha", self.command)
            self.assertEqual(restart.readback(r)["status"], "pass")
            self.assertIsNone(restart.readback(dict(r, revision="different")))
            self.assertIsNone(restart.readback(dict(r, id="other")))
            self.path.write_text("print('bad JSON')")
            self.assertIsNone(restart.readback(r))
            self.assertEqual(restart.capabilities(), {})

    def test_native_replay_duplicates_ack_then_completion_and_conflict(self):
        ack = self.native.send(self.r, self.r["packet"])
        self.assertEqual(ack["status"], "received")
        done = {"session": "first", "receipt": dict(ack, status="pass", checks=["ok"])}
        self.client.batch = [self.client.event, done, done]
        restarted = NativeHarness("alpha", self.client)
        self.assertEqual(restarted.readback(self.r), done["receipt"])
        self.client.batch.append(dict(done, receipt=dict(ack, status="refused")))
        self.assertIsNone(restarted.readback(self.r))
        self.assertEqual(self.client.calls, 1)

    def test_reject_foreign_recipients_malformed_receipts_and_stale_sessions(self):
        r = self.r
        self.assertIsNone(self.native.send(reserve("beta"), r["packet"]))
        self.assertIsNone(self.native.send(r, {}))
        self.assertIsNone(self.native.send(dict(r, packet=dict(r["packet"], project="beta")),
                                           dict(r["packet"], project="beta")))
        packet = dict(r["packet"], operation="review")
        self.assertIsNone(self.native.send(dict(r, action="review", packet=packet), packet))
        self.assertEqual(self.client.calls, 0)
        ack = self.native.send(r, r["packet"])
        for field in (*r.keys(), "evidence", "native_id", "status"):
            self.client.batch = [dict(self.client.event, receipt={**ack, field: ""})]
            self.assertIsNone(self.native.readback(r), field)
        self.client.batch = [dict(self.client.event, session="other")]
        self.assertIsNone(self.native.readback(r))
        self.client.batch = [dict(self.client.event, receipt=dict(ack, status="refused"))]
        self.assertEqual(self.native.readback(r)["status"], "refused")
        self.client.session = "other"
        self.assertIsNone(self.native.readback(r))
        self.assertIsNone(NativeHarness("alpha", self.client).readback(r))
        self.assertEqual(self.client.calls, 1)


PROPOSAL = dict(id="p", outcome="seat", criterion="seat-limit", action="check",
                information="observe contention", cost=0, stop="once")
CHAT = {"choices": [{"finish_reason": "stop", "message": {
    "content": json.dumps({"proposals": [PROPOSAL]})}}],
    "usage": {"prompt_tokens": 4, "completion_tokens": 7}}
MESSAGES = {"stop_reason": "end_turn", "content": [{"type": "text",
            "text": json.dumps({"proposals": [PROPOSAL]})}],
            "usage": {"input_tokens": 4, "output_tokens": 7}}


class Recorded(BaseHTTPRequestHandler):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((request, self.headers.get("Authorization")))
        if self.path == "/slow":
            sleep(.15)
        self.send_response(302 if self.path == "/redirect" else 200)
        self.send_header("Location", "/chat")
        self.end_headers()
        try:
            self.wfile.write(json.dumps(self.server.recordings.get(self.path)).encode())
        except BrokenPipeError:
            pass

    def log_message(self, *args):
        pass


class ModelTest(unittest.TestCase):
    def setUp(self):
        service = HTTPServer(("127.0.0.1", 0), Recorded)
        self.addCleanup(service.server_close)
        self.requests = service.requests = []
        self.recordings = service.recordings = {"/chat": CHAT, "/messages": MESSAGES}
        self.base = "http://127.0.0.1:" + str(service.server_port)
        thread = Thread(target=service.serve_forever, args=(.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(service.shutdown)
        self.context = dict(project="alpha", policy_version="v1", secret="private",
                            gaps=[dict(outcome="1", criterion="limit", notes="private")])

    def test_independent_swaps_share_instructions_and_isolate_project(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"OPENAI_API_KEY": "private"}):
            tracker = Mock()
            tracker.read.return_value = {"events": [], "cursor": "0", "complete": True}
            for project in ("alpha", "beta"):
                for kind in ("native", "subprocess"):
                    for family in ("chat", "messages"):
                        root = Path(tmp) / f"{project}-{kind}-{family}"
                        root.mkdir()
                        script = root / "worker.py"
                        script.write_text(CHILD)
                        client = Client()
                        store = Store(root / "store.db", project)
                        config = make_config(project)
                        config.update(permissions=["worker"], harness={"kind": kind},
                                      model=dict(family=family, endpoint=self.base + "/" + family))
                        config["identity"]["root"] = str(root)
                        adapter = make_harness(config, client=client, command=[sys.executable, str(script)])
                        model = make_model(config)
                        report = scan_once(config, store, adapter, model, tracker, lambda: 100)
                        self.assertEqual(len(report["sent"]), 1)
                        self.assertEqual(store.replay(report["scan_id"]), report["selection"])
                        self.assertEqual(model.last_usage, dict(input_tokens=4, output_tokens=7, billable_usage=0))
                        if kind == "native":
                            client.event["receipt"]["status"] = "pass"
                            report = scan_once(config, store, adapter, model, tracker, lambda: 101)
                            self.assertEqual(client.calls, 1)
                        self.assertTrue(report["outcomes"]["seat"]["verified"])
                        receipt = store.evidence("seat")["reservations"][0]["receipts"][-1]
                        self.assertEqual(receipt["project"], project)
                        self.assertEqual(receipt["native_id"], "native" if kind == "native" else "child")
            self.assertEqual(len(self.requests), 8)
            prompts = set()
            for body, auth in self.requests:
                self.assertIsNone(auth)
                self.assertNotIn("private", json.dumps(body))
                prompts.add(body.get("system", body["messages"][0]["content"]))
            self.assertEqual(len(prompts), 1)

    def test_refusal_budget_and_malformed_responses(self):
        for family, refusal, exhausted, bad in (
            ("chat", {"choices": [{"finish_reason": "content_filter"}]},
             {"choices": [{"finish_reason": "length", "message": {}}]}, dict(CHAT, usage={})),
            ("messages", {"stop_reason": "refusal"}, {"stop_reason": "max_tokens"},
             dict(MESSAGES, content=[{"type": "text", "text": '{"proposals":[false]}'}])),
        ):
            model = FixtureModel("alpha", family, self.base + "/" + family)
            for recording, error, outcome in ((refusal, Refused, "refused"),
                                              (exhausted, ValueError, "budget"),
                                              (bad, ValueError, "malformed")):
                self.recordings["/" + family] = recording
                with self.assertRaises(error):
                    model.propose(self.context, 1)
                self.assertEqual(model.last_outcome, outcome)

    def test_invalid_endpoints_idle_budget_foreign_context_redirect_and_timeout(self):
        for endpoint in ("https://example.invalid", "http://user@127.0.0.1:80", self.base + "?key=x"):
            with self.assertRaises(ValueError):
                FixtureModel("alpha", "chat", endpoint)
        model = FixtureModel("alpha", "chat", self.base + "/redirect")
        self.assertEqual(model.propose(self.context, 0), [])
        self.assertEqual(model.propose(dict(self.context, gaps=[]), 1), [])
        with self.assertRaises(ValueError):
            model.propose(dict(self.context, project="beta"), 1)
        self.assertEqual(self.requests, [])
        with self.assertRaises(ValueError):
            model.propose(self.context, 1)
        self.assertNotIn("private", json.dumps(self.requests))
        with self.assertRaises(ValueError):
            FixtureModel("alpha", "chat", self.base + "/slow", timeout=.05).propose(self.context, 1)
        self.assertEqual(len(self.requests), 2)
