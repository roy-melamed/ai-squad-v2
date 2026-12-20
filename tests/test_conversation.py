from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import socketserver
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from ai_squad.v2 import conversation as chat


class Chat(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.projects = {p: dict(engine=dict(project=p, repository=p, approval="a", generation="g", human="owner"),
                                 jira=dict(routes={p+"-1": dict(authorized=True), p+"-2": dict(authorized=True)}),
                                 holds=[p+"-2"]) for p in ["ABC", "XYZ"]}
        for name, data in [("delivery-registry", dict(projects=self.projects)),
                           ("chat", dict(projects={}, default=dict(default="one", models={"one": {}, "two": {}})))]:
            path = self.root / (name+".json")
            path.write_text(json.dumps(data))
            path.chmod(0o600)
        with closing(chat.database(self.root)):
            pass

    def test_socket_queue_dedup_bound_to_route_and_scope(self):
        path = self.root / "chat.sock"
        with socketserver.UnixStreamServer(str(path), chat.Handler) as server:
            server.root = self.root
            def send(message):
                thread = Thread(target=server.handle_request)
                thread.start()
                response = chat.request(self.root, "ABC", "", message)
                thread.join()
                return response
            for key in ("ABC-2", "XYZ-1", "ABC-3"):
                self.assertIn("Nothing queued", send("/queue " + key))
            self.assertIn("next scheduled", send("/queue ABC-1"))
            self.assertIn("already queued", send("/queue ABC-1"))
            b = self.projects["ABC"]
            self.assertFalse(chat.pending(self.root, self.projects["XYZ"]))
            changed = deepcopy(b)
            changed["jira"]["routes"]["ABC-1"]["revision"] = "new"
            self.assertFalse(chat.pending(self.root, changed))
            self.projects["ABC"] = b = changed
            (self.root / "delivery-registry.json").write_text(json.dumps(dict(projects=self.projects)))
            self.assertIn("next scheduled", send("/queue ABC-1"))
            queued = chat.pending(self.root, b)
            self.assertEqual(list(queued), ["ABC-1"])
            report = dict(outcomes={"ABC-1": dict(state="held", next_action="check")}, errors=[])
            chat.publish(self.root, b, queued, report, {})
            self.assertFalse(chat.pending(self.root, b))
            self.assertIn("ABC-1 · held", send("/status"))

    def test_text_cannot_dispatch_or_cross_model_or_project(self):
        with patch.object(chat, "ask", return_value="/queue ABC-1") as model:
            chat.exchange(self.root, "ABC", "", "plan")
            self.assertIn("grilling", chat.RULES)
            self.assertTrue(model.called)
            self.assertFalse(chat.pending(self.root, self.projects["ABC"]))
            self.assertIn("plan", chat.exchange(self.root, "ABC", "", "/history"))
            for project, alias in [("XYZ", ""), ("ABC", "two")]:
                self.assertNotIn("plan", chat.exchange(self.root, project, alias, "/history"))
            with self.assertRaises(ValueError):
                chat.exchange(self.root, "ABC", "other", "question")

    def test_command_uses_json_stdin(self):
        script = "import sys,json;print(json.dumps(dict(reply=json.load(sys.stdin)['message'])))"
        self.assertEqual(chat.ask(dict(type="command", argv=["/usr/bin/python3", "-c", script]),
                                  dict(message="a test")), "a test")
