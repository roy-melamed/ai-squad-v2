"""Drive real CloudJira verification and request construction against a local wire fixture."""
from contextlib import nullcontext
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from ai_squad.v2 import cloud, delivery_jira as jira
from ai_squad.v2.delivery import DeliveryLedger, scan_once


CLOUD = "cb9a92f9-c26a-44ff-8b05-cad10710fa23"
PROJECT = {"key": "ABC", "id": "7"}
QUESTION = dict(id="q1", recommendation="Proceed", tradeoff="Time", waiting="Blocks testing")


class DeliveryJiraTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        for name in ("read", "write", "key"):
            value = "ac" * 32 if name == "key" else dict(cloud=CLOUD, email="robot", token=name)
            (root / name).write_text(json.dumps(value))
            (root / name).chmod(0o600)
        route = dict(id="101", revision="src", criterion="test", expected="verified", authorized=True,
                     owner="worker", status="20", dependencies={}, question=QUESTION)
        self.config = dict(project="ABC", project_id="7", site="fake.atlassian.net", root=str(root),
                           human="owner", agents="robot", client="/missing", connection="test",
                           owners={"worker": "1", "human": "2"}, field="customfield_18",
                           active={"20": "Open", "21": "Question", "22": "Review", "23": "Working"},
                           excluded={"24": "Complete"}, credential=str(root / "read"),
                           write_credential=str(root / "write"), signing_key=str(root / "key"),
                           repository="repo", generation="g", routes={"ABC-1": route}, holds=[],
                           roles={"worker": "worker", "owner": "human", "coord": "worker"},
                           states=dict(open="20", decision="21", active="23", acceptance="22",
                                       held="20", investigation="20"), human_only=["24"],
                           transitions={"20": {"21": "30", "22": "31", "23": "32"}, "21": {"20": "33"}})
        self.done = self.empty_screen = False
        self.comment_screen = {"comment": {"operations": ["add"]}}
        self.terminal_targets = set()
        self.ledger = None
        self.changes = []
        self.grants = []
        self.comment_loss = self.before_comment = False
        self.fields = dict(project=PROJECT, status=self.stage("20"), assignee=self.user("robot"),
                           customfield_18={"id": "1"}, labels=[], issuelinks=[], updated="initial",
                           summary="Example", description=None)
        self.posts, self.history = [], []
        self.lost, self.partial, self.deny, self.drift = False, False, "", False
        self.identity = "robot"
        self.authorized_jobs = {"op"}
        for mock in (patch.object(cloud, "_get", self.get), patch.object(jira, "HTTPSConnection", self.connect),
                     patch.object(cloud, "_writer", lambda _: nullcontext(self))):
            mock.start()
            self.addCleanup(mock.stop)
        self.client = self.tracker()

    def tracker(self):
        def grant(job, proof):
            self.grants.append(deepcopy(proof))
            return proof == tracker.comment_authorization(job)
        tracker = jira.DeliveryJira(self.config, authorize=lambda job: job["id"] in self.authorized_jobs,
                                    ledger=self.ledger, authorize_comment=grant)
        return tracker

    def user(self, account):
        return {"accountId": account, "active": True}

    def stage(self, status):
        return {"id": status, "name": self.config["active"][status],
                "statusCategory": {"key": "done" if self.done or status in self.terminal_targets else "indeterminate"}}

    def get(self, host, path, auth=None):
        if host == self.config["site"]:
            self.assertIsNone(auth)
            return {"cloudId": CLOUD}
        self.assertEqual(host, "api.atlassian.com")
        prefix = f"/ex/jira/{CLOUD}/rest/api/3/"
        self.assertTrue(path.startswith(prefix) and auth.startswith("Basic "))
        route = urlsplit(path).path[len(prefix):]
        if route == "myself":
            return self.user(self.identity)
        if route == "project/ABC":
            return PROJECT
        if route == "mypermissions":
            return {"permissions": {p: {"havePermission": self.deny != p} for p in cloud.CloudJira.PERMISSIONS}}
        if route == "issue/101":
            return dict(id="101", key="ABC-1", fields=deepcopy(self.fields))
        if route == "issue/101/comment":
            return dict(startAt=0, total=len(self.history), comments=deepcopy(self.history))
        if route == "issue/101/changelog":
            args = parse_qs(urlsplit(path).query)
            start = int(args["startAt"][0])
            return dict(startAt=start, total=len(self.changes), values=deepcopy(self.changes[start:]),
                        isLast=True)
        if route == "issue/101/transitions":
            if self.drift:
                self.fields["updated"] = "changed"
            return {"transitions": [dict(id=ident, to=self.stage(status),
                                         fields={} if self.empty_screen else {
                                             "assignee": {}, "customfield_18": {}, "labels": {},
                                             **self.comment_screen})
                                    for status, ident in self.config["transitions"][
                                        self.fields["status"]["id"]].items()]}
        if route == "user":
            return self.user("owner" if "accountId=owner" in path else "robot")
        self.fail(route)

    def connect(self, host, timeout):
        self.assertEqual((host, timeout), ("api.atlassian.com", 10))
        return self

    def request(self, method, path, body, headers):
        self.assertEqual(headers["Authorization"], self.client.writer.auth)
        self.assertNotEqual(headers["Authorization"], self.client.reader.auth)
        change = json.loads(body)
        self.posts.append(change)
        before = deepcopy(self.fields)
        if method == "POST":
            self.assertTrue(path.endswith("/issue/101/transitions"))
            transitions = self.config["transitions"][self.fields["status"]["id"]]
            target = next(s for s in transitions if transitions[s] == change["transition"]["id"])
            self.fields["status"] = self.stage(target)
        else:
            self.assertEqual(method, "PUT")
            self.assertTrue(path.endswith("/issue/101"))
        if not self.partial:
            self.fields.update(change.get("fields", {}))
            self.fields["assignee"]["active"] = True
            for op in change.get("update", {}).get("labels", []):
                if "remove" in op:
                    self.fields["labels"].remove(op["remove"])
                else:
                    self.fields["labels"].append(op["add"])
        if "comment" in change.get("update", {}):
            self.comment("robot", change["update"]["comment"][0]["add"]["body"])
        else:
            self.changelog(before, change)

    def changelog(self, before, args):
        self.fields["updated"] = "edited-" + str(len(self.changes))
        items = []
        for field, ident in (("assignee", "accountId"), ("status", "id"), ("customfield_18", "id")):
            if before[field][ident] != self.fields[field][ident]:
                items.append({"fieldId": field, "from": before[field][ident], "to": self.fields[field][ident]})
        if before["labels"] != self.fields["labels"]:
            items.append(dict(fieldId="labels", fromString=" ".join(before["labels"]),
                              toString=" ".join(self.fields["labels"])))
        self.changes.append(dict(id=str(1000 + len(self.changes)), created=self.fields["updated"],
                                 author=self.user("robot"), items=items,
                                 historyMetadata=deepcopy(args.get("historyMetadata"))))

    def getresponse(self):
        if self.lost:
            raise TimeoutError
        return type("Response", (), dict(status=204))()

    def close(self):
        pass

    tools = ["addCommentToJiraIssue"]

    def invoke(self, tool, **args):
        if tool == "atlassianUserInfo":
            return dict(account_id=self.identity, account_status="active")
        if tool == "getAccessibleAtlassianResources":
            return [dict(url="https://fake.atlassian.net", id=CLOUD, scopes=["write:jira-work"])]
        if tool == "getVisibleJiraProjects":
            return dict(isLast=True, values=[PROJECT])
        if tool in ("transitionJiraIssue", "editJiraIssue"):
            self.assertEqual(args["issueIdOrKey"], "101")
            self.assertEqual(args["cloudId"], CLOUD)
            self.assertNotIn("comment", args.get("update", {}))
            self.posts.append(args)
            before = deepcopy(self.fields)
            if tool == "transitionJiraIssue":
                transitions = self.config["transitions"][self.fields["status"]["id"]]
                target = next(status for status, ident in transitions.items()
                              if args["transition"] == {"id": ident})
                self.fields["status"] = self.stage(target)
            if not self.partial:
                self.fields.update(deepcopy(args.get("fields", {})))
                self.fields["assignee"]["active"] = True
                for op in args.get("update", {}).get("labels", []):
                    if "remove" in op:
                        self.fields["labels"].remove(op["remove"])
                    else:
                        self.fields["labels"].append(op["add"])
            self.changelog(before, args)
            if self.during_edit:
                self.during_edit()
            if self.lost:
                raise TimeoutError()
            return {"success": True}
        self.assertEqual(tool, "addCommentToJiraIssue")
        self.posts.append(args)
        if self.before_comment:
            raise TimeoutError()
        self.comment("robot", json.loads(args["commentBody"]))
        if self.comment_loss:
            raise TimeoutError()

    def comment(self, author, body):
        ident = str(100 + len(self.history))
        self.history.append(dict(id=ident, author=self.user(author), updateAuthor=self.user(author),
                                 created=ident, updated=ident, body=body))
        self.fields["updated"] = ident

    def outcome(self):
        return self.client.read()["outcomes"][0]

    def job(self, **projection):
        view = dict(state="decision", owner="owner", candidate="src", question=QUESTION,
                    next_action="human reply", next_check=42.33, last_result=None)
        view.update(projection)
        intent = dict(project="ABC", outcome="ABC-1", source=self.outcome()["source"],
                      revision="src", projection=view)
        return dict(project="ABC", outcome="ABC-1", criterion="test", revision="src", id="op",
                    action="project", worker="tracker", packet=dict(generation="g", repository="repo",
                    operation="project", input_revision="src", intent=intent))

    def apply(self, job):
        if self.ledger:
            self.ledger.reserve(job)
        return self.client.apply(job, job["packet"]["intent"])

    def test_atomic_change_lost_response_and_restart_readback(self):
        job = self.job()
        self.lost = True
        with self.assertRaises(TimeoutError):
            self.apply(job)
        self.client = self.tracker()
        receipt = self.client.readback(job)
        self.assertEqual(receipt["observed"], job["packet"]["intent"])
        self.assertEqual(receipt, self.apply(job))
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.fields["assignee"]["accountId"], "owner")
        self.assertEqual(self.fields["customfield_18"]["id"], "2")
        self.assertEqual(self.fields["status"]["id"], "21")
        self.assertEqual(self.outcome()["projection"], job["packet"]["intent"]["projection"])
        self.assertIn("Reply · proceed q1 src", cloud._text(self.history[0]["body"]))

    def test_only_exact_plain_unedited_human_reply_after_bound_prompt(self):
        reply = jira._body("proceed q1 src")
        self.comment("owner", reply)
        self.apply(self.job())
        self.comment("owner", jira._body("proceed q1 src?"))
        self.comment("owner", jira._body("proceed q2 src"))
        self.comment("owner", jira._body("proceed q1 old"))
        self.comment("owner", jira._body("accept q1 src"))
        self.comment("other", reply)
        self.comment("owner", reply)
        self.history[-1]["updated"] = "edited"
        quote = deepcopy(reply)
        quote["content"][0]["type"] = "blockquote"
        self.comment("owner", quote)
        self.assertEqual(self.outcome()["replies"], [])
        self.comment("owner", reply)
        self.assertEqual(self.outcome()["replies"], [dict(verified=True, question="q1", author="owner",
                         decision="proceed", revision="src", id=self.history[-1]["id"])])

    def test_accept_only_exact_candidate_and_no_human_transition(self):
        view = dict(state="acceptance", candidate="sha", last_result="evidence")
        self.apply(self.job(**view))
        view.update(state="accepted", question=None, next_action="none")
        self.comment("owner", jira._body("accept q1 old"))
        with self.assertRaises(ValueError):
            self.apply(self.job(**view))
        self.comment("owner", jira._body("accept q1 sha"))
        self.assertEqual(self.apply(self.job(**view))["status"], "pass")
        self.assertNotIn("transition", self.posts[-1])
        self.assertEqual(self.fields["status"]["id"], "22")

    def test_partial_receipt_tampering_and_duplicate_marker(self):
        self.partial = True
        job = self.job()
        self.assertIsNone(self.apply(job))
        self.assertTrue(self.outcome()["held"])
        self.assertIsNone(self.apply(job))
        self.assertEqual(len(self.posts), 1)
        original = self.history[0]["body"]
        self.history[0]["body"] = jira._body(cloud._text(original).replace("q1", "q2"))
        with self.assertRaises(ValueError):
            self.client.readback(job)
        self.history[0]["body"] = original
        self.comment("robot", original)
        with self.assertRaises(ValueError):
            self.client.readback(job)

    def test_held_unauthorized_stale_and_wrong_generation_cannot_mutate(self):
        for change in (dict(holds=["ABC-1"]), dict(human_only=["20"]), dict(generation="other")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                jira.DeliveryJira(dict(self.config, **change), authorize=lambda _: True).apply(
                    self.job(), self.job()["packet"]["intent"])
        job = self.job()
        with self.assertRaises(ValueError):
            jira.DeliveryJira(self.config).apply(job, job["packet"]["intent"])
        self.fields["updated"] = "stale"
        with self.assertRaises(ValueError):
            self.apply(job)
        self.drift = True
        with self.assertRaises(ValueError):
            self.apply(self.job())
        self.assertEqual(self.posts, [])

    def test_native_identity_permission_and_terminal_stage_guards(self):
        job = self.job()
        for field, bad in [("identity", "owner"), ("deny", "ADD_COMMENTS"), ("deny", "EDIT_ISSUES"),
                           ("deny", "ASSIGN_ISSUES"), ("deny", "TRANSITION_ISSUES"), ("done", True)]:
            previous = getattr(self, field)
            setattr(self, field, bad)
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.apply(job)
            setattr(self, field, previous)
        self.assertEqual(self.posts, [])

    def test_label_ownership_update_preserves_other_labels(self):
        self.config["field"] = None
        self.config["owners"] = {"worker": "role-a", "human": "role-b"}
        self.fields["labels"] = ["important", "role-a"]
        self.client = self.tracker()
        self.assertEqual(self.apply(self.job())["status"], "pass")
        self.assertEqual(self.fields["labels"], ["important", "role-b"])

    def test_oauth_comment_only_and_investigation_deadline(self):
        del self.config["write_credential"]
        self.client = self.tracker()
        with self.assertRaises(ValueError):
            self.apply(self.job())
        job = self.job(state="investigation", owner="coord", question=None, deadline=102,
                       last_result="failing", next_action="investigate")
        self.assertEqual(self.apply(job)["observed"], job["packet"]["intent"])
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0]["issueIdOrKey"], "101")

    def test_engine_restart_then_reply_advances_once_after_ack(self):
        config = dict(project="ABC", repository="repo", approval="prd", generation="g", human="owner",
                      coordinator="coord", max_repairs=1, capacity=2, next_check_seconds=60,
                      investigation_seconds=3600)
        checks = SimpleNamespace(authorize=lambda cfg, snapshot: dict(
            cfg, verified=True, writer=True, evidence="fixture://lock"))
        binding = dict(project="ABC", repository="repo", worker="worker", session="s1", lease="l1",
                       principal="tester", capabilities=["assess"], verified=True)
        sends = []

        def work(job, packet):
            sends.append(job)
            return dict(job, status="received", native_id="ack", evidence="fixture://ack",
                        session="s1", lease="l1")

        worker = SimpleNamespace(discover=lambda *_: [binding], send=work, readback=lambda _: None)
        self.config["transitions"]["21"]["23"] = "34"

        def scan(existing=True, now=1234.5):
            log = DeliveryLedger(self.config["root"], "ABC", existing=existing)
            self.client = jira.DeliveryJira(
                self.config, authorize=lambda job: (job, None) in log.rows())
            return scan_once(config, log, self.client, worker, checks, lambda: now)

        self.lost = True
        self.assertEqual(len(scan(False)["sent"]), 1)
        self.assertEqual(len(self.posts), 1)
        self.lost = False
        self.assertEqual(len(scan()["reconciled"]), 1)
        self.assertFalse(sends)
        self.comment("owner", jira._body("proceed q1 src"))
        report = scan()
        self.assertEqual(report["errors"], [], report)
        self.assertEqual(self.outcome()["projection"]["state"], "active")
        self.assertEqual(self.fields["assignee"]["accountId"], "robot")
        self.assertEqual(scan()["sent"], [])
        expired = scan(now=3000)
        self.assertEqual(expired["sent"], [])
        self.assertEqual(expired["overdue"], ["ABC-1"])
        self.assertEqual((len(self.posts), len(sends)), (2, 1))
        self.history[1]["updated"] = "edited"
        self.assertFalse(self.outcome()["replies"])
        self.assertEqual(scan(now=3100)["outcomes"]["ABC-1"]["state"], "held")

    def test_unconfirmed_dependencies_and_incomplete_history_never_advance(self):
        self.fields["issuelinks"] = [{"type": {"name": "Blocks"}, "inwardIssue": {"key": "ABC-2"}}]
        self.assertFalse(self.outcome()["dependencies_ready"])
        with self.assertRaises(ValueError):
            self.apply(self.job())
        self.config["routes"]["ABC-1"]["dependencies"] = {"ABC-2": ["102", "24", "old"]}
        self.config["holds"] = ["ABC-2"]
        self.client = self.tracker()
        self.assertFalse(self.outcome()["dependencies_ready"])
        with patch.object(self.client.reader, "_comments", side_effect=ConnectionError):
            snapshot = self.client.read()
            self.assertFalse(snapshot["complete"])
            self.assertIsNone(snapshot["watermark"])
        self.assertEqual(self.posts, [])

    def test_missing_signature_holds_only_affected_route(self):
        self.apply(self.job())
        original = cloud._text(self.history[-1]["body"])
        self.history[-1]["body"] = jira._body(original.rsplit("\n", 1)[0])
        self.assertTrue(self.outcome()["held"])
        self.assertFalse(self.outcome()["authorized"])
        self.assertEqual(self.outcome()["replies"], [])

    def oauth(self):
        self.config.pop("write_credential", None)
        self.ledger = DeliveryLedger(self.config["root"], "ABC")
        self.client = self.tracker()
        self.during_edit = None
        transition = dict(type="object", properties={"id": {"type": "string"}})
        fields = dict(type="object", additionalProperties={})
        self.tools = {
            "addCommentToJiraIssue": {},
            "transitionJiraIssue": {"inputSchema": {"properties": {
                "transition": transition, "fields": fields, "update": {"type": "object"},
                "historyMetadata": {"type": "object"}}}},
            "editJiraIssue": {"inputSchema": {"properties": {"fields": fields}}},
        }

    def test_oauth_transition_then_signed_confirmation_no_duplicate(self):
        self.oauth()
        job = self.job()
        receipt = self.apply(job)
        self.assertEqual(receipt["observed"], job["packet"]["intent"])
        self.assertEqual(self.posts[0]["fields"], {
            "assignee": {"accountId": "owner"}, "customfield_18": {"id": "2"}})
        self.assertEqual(self.tracker().readback(job), receipt)
        self.assertEqual(self.apply(job), receipt)
        self.assertEqual(len(self.posts), 2)

    def phase_mapping(self):
        self.config["active"].update({"25": "Fixing", "26": "Inspecting", "27": "Testing"})
        self.config["active_by_phase"] = {"repair": "25", "review": "26", "test": "27"}
        self.config["transitions"]["20"]["25"] = "35"
        self.config["transitions"]["25"] = {"26": "36"}
        self.config["transitions"]["26"] = {"27": "37"}

    def test_queued_phases_move_before_acknowledged_test_and_reconcile_once(self):
        self.phase_mapping()
        self.config["queued_by_phase"] = {"review": "25", "test": "26"}
        self.empty_screen = True
        self.oauth()
        for state, phase, target in (("open", "review", "25"), ("open", "test", "26"), ("active", "test", "27")):
            job = self.job(state=state, owner="worker", question=None, next_action=phase)
            job["id"] = state + phase
            self.authorized_jobs.add(job["id"])
            result = self.apply(job)
            self.assertEqual(result["status"], "pass")
            self.assertEqual(self.fields["status"]["id"], target)
            self.client = self.tracker()
            self.assertEqual(self.client.readback(job), result)
        self.assertEqual(len(self.posts), 6)
        for unsafe in ({"test": "24"}, {"review": "22"}, {"retire": "25"}):
            self.config["queued_by_phase"] = unsafe
            with self.assertRaises(ValueError):
                self.tracker()

    def test_active_phase_zero_field_transitions_and_restart_replay(self):
        self.phase_mapping()
        self.empty_screen = True
        self.oauth()
        for phase, target in self.config["active_by_phase"].items():
            with self.subTest(phase=phase):
                job = self.job(state="active", owner="worker", question=None, next_action=phase)
                job["id"] = "phase-" + phase
                self.authorized_jobs.add(job["id"])
                receipt = self.apply(job)
                self.assertEqual(receipt["status"], "pass")
                self.assertEqual(self.fields["status"]["id"], target)
                self.assertNotIn("fields", self.posts[-2])
                self.assertEqual(self.outcome()["projection"], receipt["observed"]["projection"])
                self.client = self.tracker()
                self.assertEqual(self.client.readback(job), receipt)
                count = len(self.posts)
                self.assertEqual(self.apply(job), receipt)
                self.assertEqual(len(self.posts), count)

        self.config["active_by_phase"] = {"repair": "25", "review": "27", "test": "26"}
        self.client = self.tracker()
        self.assertTrue(self.outcome()["held"])
        self.assertEqual(len(self.posts), 6)

    def test_active_phase_rejects_incompatible_mappings_and_native_terminal_target(self):
        self.phase_mapping()
        for invalid in ({"retire": "25"}, {"repair": "24"}, {"review": "22"}, {"test": "99"}):
            self.config["active_by_phase"] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.tracker()
        self.config["active_by_phase"] = {"repair": "25"}
        self.client = self.tracker()
        self.terminal_targets.add("25")
        for phase in ("repair", "retire"):
            with self.subTest(phase=phase), self.assertRaises(ValueError):
                self.apply(self.job(state="active", owner="worker", question=None, next_action=phase))
        self.assertEqual(self.fields["status"]["id"], "20")
        self.assertFalse(self.posts)

    def test_active_phase_mapping_does_not_route_held_or_unacknowledged_work(self):
        self.phase_mapping()
        self.client = self.tracker()
        for state in ("open", "held", "investigation"):
            view = self.job(state=state, owner="worker", question=None,
                            next_action="repair")["packet"]["intent"]["projection"]
            self.assertEqual(self.client._status(view), "20")
        self.assertEqual(self.client._status({"state": "active", "next_action": "assess"}), "23")
        self.assertEqual(self.client._status({"state": "accepted", "next_action": "none"}), "22")

    def test_oauth_edit_owner_without_transition(self):
        self.config["states"]["decision"] = "20"
        self.oauth()
        self.assertEqual(self.apply(self.job())["status"], "pass")
        self.assertNotIn("transition", self.posts[0])
        self.assertEqual(self.fields["assignee"]["accountId"], "owner")
        self.assertEqual(len(self.posts), 2)

    def test_oauth_transition_updates_individual_owner_labels_only(self):
        self.config["field"] = None
        self.fields["labels"] = ["important", "1"]
        self.oauth()
        self.assertEqual(self.apply(self.job())["status"], "pass")
        self.assertEqual(self.posts[0]["update"], {"labels": [{"remove": "1"}, {"add": "2"}]})
        self.assertEqual(self.fields["labels"], ["important", "2"])

    def test_oauth_no_wholesale_label_replacement_or_schema_guessing(self):
        self.config["field"] = None
        self.fields["labels"] = ["important", "1"]
        self.config["states"]["decision"] = "20"
        self.oauth()
        with self.assertRaises(ValueError):
            self.apply(self.job())
        self.config["states"]["decision"] = "21"
        self.oauth()
        self.tools["transitionJiraIssue"]["inputSchema"]["properties"]["fields"]["type"] = "array"
        with self.assertRaises(ValueError):
            self.apply(self.job())
        self.assertFalse(self.posts)

    def test_oauth_partial_edit_never_confirms_or_resends(self):
        self.oauth()
        job = self.job()
        self.partial = True
        with self.assertRaises(ValueError):
            self.apply(job)
        self.assertIsNone(self.tracker().readback(job))
        with self.assertRaises(ValueError):
            self.apply(job)
        self.assertFalse(self.history)
        self.assertEqual(len(self.posts), 1)

    def test_oauth_interrupted_after_transition_stays_pending(self):
        self.oauth()
        self.lost = True
        job = self.job()
        with self.assertRaises(TimeoutError):
            self.apply(job)
        self.assertIsNone(self.tracker().readback(job))
        self.assertTrue(self.outcome()["held"])
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(self.history)

    def test_oauth_concurrent_human_change_prevents_completion(self):
        self.oauth()
        self.during_edit = lambda: self.comment("owner", jira._body("stop"))
        with self.assertRaises(ValueError):
            self.apply(self.job())
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.outcome()["replies"], [])
        self.assertEqual(self.history[0]["author"]["accountId"], "owner")

    def test_oauth_revoked_authorization_before_confirmation(self):
        self.oauth()
        self.during_edit = lambda: setattr(self.client, "authorize", lambda job: False)
        with self.assertRaises(ValueError):
            self.apply(self.job())
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(self.history)

    def restart(self):
        self.ledger = DeliveryLedger(self.config["root"], "ABC", existing=True)
        self.client = self.tracker()

    def test_recover_transition_and_comment_after_edit_with_empty_screen(self):
        self.empty_screen = self.lost = True
        self.oauth()
        job = self.job()
        with self.assertRaises(TimeoutError):
            self.apply(job)
        self.assertEqual(len(self.posts), 1)
        self.assertNotIn("transition", self.posts[0])
        self.restart()
        self.assertIsNone(self.client.readback(job))
        self.assertEqual(len(self.posts), 1)
        # The missing transition lands too, and loses its own reply.
        with self.assertRaises(TimeoutError):
            self.client.recover_comment(job)
        self.assertEqual(self.posts[1]["transition"], {"id": "30"})
        self.assertNotIn("fields", self.posts[1])
        self.restart()
        self.lost = False
        receipt = self.client.recover_comment(job)
        self.assertEqual(receipt["observed"], job["packet"]["intent"])
        self.assertEqual([p["operation"] for p in self.grants], ["transition", "comment"])
        self.assertEqual([p["native_id"] for p in self.grants], ["1000", "1001"])
        self.assertEqual(set(self.client._events(job)),
                         {"plan", "edit-receipt", "transition", "transition-receipt", "comment"})
        self.restart()
        self.assertIsNone(self.client.recover_comment(job))
        self.assertEqual(self.client.readback(job), receipt)
        self.assertEqual((len(self.posts), len(self.history)), (3, 1))

    def test_missing_edit_evidence_and_wrong_native_actor_do_not_grant_continuation(self):
        self.oauth()
        job = self.job()
        self.lost = True
        with self.assertRaises(TimeoutError):
            self.apply(job)
        self.restart()
        self.lost = False
        event = self.changes[0]
        wrong_fields = deepcopy(event)
        wrong_fields["items"][0]["from"] = "other"
        for rows in ([], [event, event], [dict(event, author=self.user("owner"))],
                     [dict(event, historyMetadata={"extraData": {"reservation": "other"}})],
                     [wrong_fields], [dict(event, created="unexpected")]):
            self.changes = rows
            with self.assertRaises(ValueError):
                self.client.recover_comment(job)
        self.assertFalse(self.grants)
        self.assertEqual(len(self.posts), 1)
        self.changes = [event]
        self.assertEqual(self.client.recover_comment(job)["status"], "pass")
        self.assertEqual(len(self.posts), 2)

    def test_proven_owner_only_edit_requires_new_fence_before_sending_comment(self):
        self.config["states"]["decision"] = "20"
        self.oauth()
        job = self.job()
        self.client.authorize_comment = lambda *_: False
        with self.assertRaises(ValueError):
            self.apply(job)
        proof = self.client.comment_authorization(job)
        self.assertEqual(proof["operation"], "comment")
        self.assertEqual(len(self.posts), 1)
        self.restart()
        self.assertEqual(self.client.comment_authorization(job), proof)
        self.assertEqual(self.client.recover_comment(job)["status"], "pass")
        self.assertEqual(len(self.posts), 2)

    def test_absent_after_uncertain_comment_is_not_evidence_of_nondelivery(self):
        self.oauth()
        job = self.job()
        self.before_comment = True
        with self.assertRaises(TimeoutError):
            self.apply(job)
        self.restart()
        self.assertIsNone(self.client.recover_comment(job))
        self.assertIsNone(self.client.readback(job))
        self.assertIsNone(self.client.comment_authorization(job))
        self.assertEqual(len(self.posts), 2)
        self.assertFalse(self.history)

    def test_comment_lost_response_settles_only_by_readback(self):
        self.oauth()
        job = self.job()
        self.comment_loss = True
        with self.assertRaises(TimeoutError):
            self.apply(job)
        self.restart()
        self.assertIsNone(self.client.recover_comment(job))
        self.assertEqual(self.client.readback(job)["status"], "pass")
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(len(self.history), 1)

    def test_original_reservation_required_for_first_edit(self):
        self.oauth()
        job = self.job()
        with self.assertRaises(ValueError):
            self.client.apply(job, job["packet"]["intent"])
        self.assertFalse(self.posts)

    def test_zero_screen_label_edits_require_atomic_add_remove_support(self):
        self.config["field"] = None
        self.fields["labels"] = ["important", "1"]
        self.empty_screen = True
        self.oauth()
        job = self.job()
        with self.assertRaises(ValueError):
            self.apply(job)
        self.assertFalse(self.posts)
        self.assertEqual(self.fields["labels"], ["important", "1"])

    def test_separate_label_edit_only_with_individual_update_capability(self):
        self.config["field"] = None
        self.fields["labels"] = ["important", "1"]
        self.empty_screen = True
        self.oauth()
        self.tools["editJiraIssue"]["inputSchema"]["properties"]["update"] = {"type": "object"}
        self.assertEqual(self.apply(self.job())["status"], "pass")
        self.assertEqual(self.posts[0]["update"]["labels"], [{"remove": "1"}, {"add": "2"}])
        self.assertEqual(self.fields["labels"], ["important", "2"])
        self.assertEqual(len(self.posts), 3)

    def test_tampered_phase_data_cannot_grant_recovery(self):
        self.oauth()
        self.lost = True
        job = self.job()
        with self.assertRaises(TimeoutError):
            self.apply(job)
        with self.ledger._db(write=True) as db:
            db.execute("UPDATE jira_effects SET record=replace(record, 'initial', 'replaced')")
        self.restart()
        with self.assertRaises(ValueError):
            self.client.recover_comment(job)
        self.assertEqual(len(self.posts), 1)

    def test_native_status_only_lost_transition_resumes_comment_once(self):
        self.phase_mapping()
        self.empty_screen = self.lost = True
        self.ledger = DeliveryLedger(self.config["root"], "ABC")
        self.client = self.tracker()
        job = self.job(state="active", owner="worker", question=None, next_action="repair")
        with self.assertRaises(TimeoutError):
            self.apply(job)
        self.assertEqual(set(self.posts[0]), {"transition", "historyMetadata"})
        self.assertFalse(self.history)
        self.restart()
        self.lost = False
        self.assertEqual(self.client.recover_comment(job)["status"], "pass")
        self.assertEqual([p["operation"] for p in self.grants], ["comment"])
        self.assertEqual(set(self.posts[1]["update"]), {"comment"})
        self.restart()
        self.assertIsNone(self.client.recover_comment(job))
        self.assertEqual(self.apply(job)["status"], "pass")
        self.assertEqual(len(self.posts), 2)

    def test_native_editable_transition_without_comment_add(self):
        self.comment_screen = {"comment": {"operations": ["set"]}}
        self.ledger = DeliveryLedger(self.config["root"], "ABC")
        self.client = self.tracker()
        self.assertEqual(self.apply(self.job())["status"], "pass")
        self.assertEqual(set(self.posts[0]), {"fields", "transition", "historyMetadata"})
        self.assertEqual(set(self.posts[1]["update"]), {"comment"})
        self.assertEqual(len(self.posts), 2)

    def test_malformed_comment_operations_never_authorize_combined_delivery(self):
        for operations in ("address", {"add": False}, None, ["add", False], ["addendum"]):
            self.comment_screen = {"comment": {"operations": operations}}
            with self.subTest(operations=operations), self.assertRaises(ValueError):
                self.apply(self.job())
            self.assertFalse(self.posts)

    def test_native_no_comment_capability_requires_durable_ledger(self):
        self.comment_screen = {}
        with self.assertRaises(ValueError):
            self.apply(self.job())
        self.assertFalse(self.posts)

    def test_native_separate_owner_labels_and_transition_with_lost_edit_reply(self):
        self.config["field"] = None
        self.fields["labels"] = ["important", "1"]
        self.empty_screen = self.lost = True
        self.ledger = DeliveryLedger(self.config["root"], "ABC")
        self.client = self.tracker()
        job = self.job()
        with self.assertRaises(TimeoutError):
            self.apply(job)
        self.assertEqual(len(self.posts), 1)
        self.assertIn("historyMetadata", self.posts[0])
        self.assertEqual(self.posts[0]["update"]["labels"], [{"remove": "1"}, {"add": "2"}])
        self.assertEqual(self.fields["labels"], ["important", "2"])
        self.assertEqual(self.fields["status"]["id"], "20")
        self.restart()
        self.lost = False
        self.assertEqual(self.client.recover_comment(job)["status"], "pass")
        self.assertEqual(self.posts[1]["transition"]["id"], "30")
        self.assertNotIn("fields", self.posts[1])
        self.assertEqual(self.fields["status"]["id"], "21")
        self.assertIn("comment", self.posts[2]["update"])
        self.restart()
        self.assertIsNone(self.client.recover_comment(job))
        self.assertEqual(len(self.posts), 3)
