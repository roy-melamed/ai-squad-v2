"""Project-neutral interview, aggregate and restart regressions."""
from copy import deepcopy
import unittest
from unittest.mock import patch

import test_delivery_service as supervisor
from ai_squad.v2 import delivery_service as runner, epics, interview, service
from ai_squad.v2.dispatch import digest
from ai_squad.v2.epic_jira import Board


class Interview(unittest.TestCase):
    def test_complete_conversation_is_enough(self):
        turn = dict(author="user", questions=["Show prices?", "Use EUR?"], answer="yes to both", source="1")
        brief = dict(schema="grill-me/1", project="P", repository="repo", owner="user", rounds=[turn],
                     open=[], specification="Display prices in EUR.")
        pin = digest(brief)

        def check(data):
            return interview.validate(data, project="P", repository="repo", owner="user", verify=lambda _: pin)

        self.assertEqual(check(brief), pin)
        for change in (dict(open=["currency"]), dict(rounds=[]), dict(rounds=[turn, turn]),
                       dict(rounds=[dict(turn, answer="")]), dict(repository="other"),
                       dict(rounds=[dict(turn, author="agent")]), dict(specification="Use USD.")):
            with self.assertRaises(ValueError):
                check(dict(brief, **change))

    def test_new_project_cannot_fall_back_to_document_vote(self):
        with self.assertRaisesRegex(ValueError, "interview"):
            runner.initialize(None, {"prd": {}})


class EpicTests(unittest.TestCase):
    def setUp(self):
        fixture = self.s = supervisor.Supervisor()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        b = self.b = fixture.binding
        b["jira"]["excluded"]["25"] = "Technical completion"
        b["acceptance"] = dict(directory=str(fixture.root), requirements={"ABC-1": ["behavior"]})
        b["epics"] = {"ABC-2": dict(id="102", type="7", agent_role="worker", complete="25",
                                    children={"ABC-1": "api"})}
        fixture.jira.fields["parent"] = {"key": "ABC-2", "id": "102"}
        self.view = dict(state="verified", candidate="frozen", last_result="proof")
        self.api = dict(method="POST", path="/booking", payload={"seat": 1}, status=201, result={"ok": True})
        self.parent = dict(issuetype={"hierarchyLevel": 1, "id": "7"}, status={"id": "20"})
        self.moves, self.lines = [], []
        self.preview = False

    def confirm_owner(self, fields, role):
        self.assertIn(role, ("human", "worker"))

    def cycle(self, *args):
        return Board.cycle(self, *args)

    def latest(self, key):
        self.directory = self.s.root
        return Board.latest(self, key)

    def technical_owner(self, fields):
        return "worker"

    def members(self, epic):
        return {key: route["id"] for key, route in self.c["routes"].items()}

    def fields(self, key, ident):
        return self.parent if key == "ABC-2" else self.s.jira.fields

    def move(self, key, ident, *, target, role, **kwargs):
        self.moves.append((key, target, role))
        if key == "ABC-2":
            self.parent["status"]["id"] = target
        else:
            self.s.jira.fields["status"] = dict(id=target, name="Technical completion", statusCategory={"key": "done"})

    def evidence(self, key, ident, lines, **kwargs):
        self.lines = lines
        self.parent["description"] = lines
        return digest(lines)

    def record(self, key, token, proofs, terminal, description):
        self.directory = self.s.root
        Board.record(self, key, token, proofs, terminal, description)

    @property
    def c(self):
        return self.b["jira"]

    def capture(self, view, kind="api", **extra):
        e = self.b["engine"]
        scope = digest([e["project"], e["repository"], e["generation"], e["approval"], "ABC-1",
                        view["candidate"], view["last_result"], kind])
        supervisor.write(self.s.root / (scope + ".example.json"),
                         dict(scope=scope, redacted=True, mode="offline", api=self.api, **extra))

    def rollup(self):
        return epics.reconcile(self, self.b, "ABC-2", {"ABC-1": self.view}, lambda *_: True)

    def test_missing_sibling_and_technical_only(self):
        children = self.b["epics"]["ABC-2"]["children"]
        self.c["routes"]["ABC-3"] = {"id": "103"}
        children.update({"ABC-1": "internal", "ABC-3": "ui"})
        self.assertEqual(self.rollup(), "incomplete")
        self.assertNotIn("ABC-2", [k for k, *_ in self.moves])
        del self.c["routes"]["ABC-3"]
        del children["ABC-3"]
        self.assertEqual(self.rollup(), "internal")
        self.assertEqual(self.moves[-1], ("ABC-2", "25", "worker"))
        self.assertFalse(self.lines)

    def test_no_wrong_parent_or_duplicate_child_or_approval_transition(self):
        self.assertEqual(epics.groups(self.b), {"ABC-1": "ABC-2"})
        self.b["epics"]["ABC-3"] = deepcopy(self.b["epics"]["ABC-2"])
        with self.assertRaises(ValueError):
            epics.groups(self.b)
        del self.b["epics"]["ABC-3"]
        self.b["epics"]["ABC-2"]["complete"] = "24"
        with self.assertRaises(ValueError):
            epics.groups(self.b)
        self.s.jira.fields["parent"]["key"] = "OTHER-3"
        with self.assertRaises(ValueError):
            self.rollup()
        self.assertFalse(self.moves)

    def test_browser_capture_and_api_bound_to_exact_result(self):
        with self.assertRaises(FileNotFoundError):
            self.rollup()
        self.capture(self.view, "both", png="0"*64, source="text")
        with self.assertRaises(ValueError):
            epics.capture(self.s.root, self.b["engine"], "ABC-1", "both", self.view)
        self.capture(self.view)
        self.assertEqual(self.rollup(), "review")
        self.assertEqual(self.lines, ['ABC-1 · offline · POST /booking {"seat":1} → 201 {"ok":true}'])
        self.view["last_result"] = "changed"
        self.assertEqual(self.rollup(), "withdrawn")
        self.capture(self.view)
        self.assertEqual(self.rollup(), "review")
        self.assertEqual(self.moves[-1], ("ABC-2", "22", "human"))
        self.view["state"] = "investigation"
        self.assertEqual(self.rollup(), "withdrawn")
        for data in (dict(path="/booking?token=x"), dict(payload={"Authorization": "test"}),
                     dict(result="story " * 90), dict(status=True)):
            with self.assertRaises(ValueError):
                epics.api_line(dict(self.api, **data))

    def test_membership_changed_and_wrong_image_stop_the_request(self):
        self.capture(self.view)
        with patch.object(self, "members", return_value={}):
            with self.assertRaises(ValueError):
                self.rollup()
        self.assertEqual(self.moves, [])
        self.capture(self.view, "ui", source="browser", png="a"*64)
        (self.s.root / ("a"*64)).write_bytes(b"not a screenshot")
        with self.assertRaises(ValueError):
            epics.capture(self.s.root, self.b["engine"], "ABC-1", "ui", self.view)

    def test_new_project_starts_with_answers_and_no_document_vote(self):
        s = self.s
        path = s.root / "interview.json"
        brief = dict(schema="grill-me/1", project="ABC", repository=self.c["repository"], owner="owner",
                     specification="Show availability.", open=[],
                     rounds=[dict(author="owner", questions=["Show availability?"], answer="Yes", source="1")])
        supervisor.write(path, brief)
        self.b["prd"] = dict(kind="interview", repository=self.c["repository"], path=str(path),
                             sha256=service.file_hash(path))
        self.b["engine"]["approval"] = self.b["prd"]["sha256"]
        archive = s.root / "channel"
        archive.mkdir(mode=0o700)
        self.b["gate"] = dict(interviews=str(archive))
        self.b["handover"] = self.b["prd"]
        source = archive / (digest([self.c["repository"], "ABC", "owner", ["1"]]) + ".json")
        record = dict(brief, resolved=True, revoked=False, brief=digest(brief))
        supervisor.write(source, record)
        runner.initialize(s.state, self.b)
        runner._verification(s.state, self.b)
        supervisor.write(source, dict(record, revoked=True))
        with self.assertRaises(ValueError):
            runner._verification(s.state, self.b)
        supervisor.write(source, record)
        supervisor.write(path, dict(brief, open=["availability"]))
        with self.assertRaises(ValueError):
            runner._verification(s.state, self.b)

    def test_scheduled_partial_coverage_runs_disposable_inspector_once(self):
        from ai_squad.v2 import inspector
        s = self.s
        inspector.provision(self.b, s.root)
        tracker = runner.DeliveryJira(self.c)
        tracker.epics = self.b["epics"]
        self.b["watermark"] = tracker.read()["watermark"]
        supervisor.write(s.registry, s.document)
        s.grant["binding"] = digest(self.b)
        s.prepare()
        with patch("ai_squad.v2.epic_jira.Board", return_value=self):
            for _ in range(18):
                report = s.run_mode()["reports"]["ABC"]
            self.assertEqual(report["states"]["ABC-1"], "held")
            rows = runner._rows(s.folder, "ABC")
            jobs = [(j, r) for j, r in rows if j["action"] == "investigate"]
            self.assertEqual(len(jobs), 1, [(j["action"], r and r["status"]) for j, r in rows])
            self.assertEqual(jobs[0][1]["status"], "pass")
            self.assertTrue(jobs[0][1]["evidence"].startswith("missing-record/"))
            self.assertEqual(runner._live(s.folder), 0)
            self.assertEqual(self.moves, [])

    def test_supervisor_review_test_epic_then_repeat_scan(self):
        s = self.s
        tracker = runner.DeliveryJira(self.c)
        tracker.epics = self.b["epics"]
        self.b["watermark"] = tracker.read()["watermark"]
        supervisor.write(s.registry, s.document)
        s.grant["binding"] = digest(self.b)
        s.prepare()
        def observed(job, result, *, final_fence=None):
            if final_fence:
                self.assertTrue(final_fence())
            last = result["evidence"] + "/coverage/check"
            self.capture(dict(candidate=job["revision"], last_result=last))
            return "check", []
        with patch.object(runner, "_coverage_reader", return_value=observed), \
                patch("ai_squad.v2.epic_jira.Board", return_value=self):
            for _ in range(16):
                report = s.run_mode()["reports"]["ABC"]
                if report["states"]["ABC-1"] == "verified":
                    break
            self.assertEqual(self.moves, [("ABC-1", "25", "worker"), ("ABC-2", "22", "human")])
            report = s.run_mode()["reports"]["ABC"]
            self.assertEqual(report["states"]["ABC-1"], "verified")
            self.assertEqual(report["reservations"], 0)
            self.assertEqual(len(self.moves), 2)
        work = [j["action"] for j, r in runner._rows(s.folder, "ABC") if j["action"] in runner.delivery._WORK]
        self.assertEqual(work, ["assess", "repair", "review", "test"])
        self.assertFalse(any("State · acceptance" in str(post) for post in s.jira.posts))

    def test_real_board_preserves_tester_and_reconciles_lost_response(self):
        self.c["owners"]["tester"] = "3"
        self.s.jira.fields["customfield_18"] = {"id": "3"}
        tracker = runner.DeliveryJira(self.c)
        board = Board(tracker, self.s.root / "journal", lambda: True)
        shadow = Board(tracker, self.s.root / "journal", lambda: False, preview=True)
        done = dict(id="25", name="Technical completion", statusCategory={"key": "done"})

        def read(path, **kwargs):
            if path == "issue/ABC-1/transitions":
                return {"transitions": [{"id": "40", "to": done}]}
            self.assertEqual(path, "issue/ABC-1")
            return {"key": "ABC-1", "id": "101", "fields": deepcopy(self.s.jira.fields)}

        def finish(adapter):
            role = adapter.technical_owner(self.s.jira.fields)
            adapter.move("ABC-1", "101", target="25", role=role, allowed={"20", "25"}, parent="ABC-2")

        with patch.object(tracker.reader, "_api", read), patch("ai_squad.v2.epic_jira.HTTPSConnection") as http:
            finish(shadow)
            self.assertEqual(shadow.operations, [["101", "transition", "20", "25"]])
            http.assert_not_called()
            http.return_value.getresponse.side_effect = TimeoutError()
            with self.assertRaises(TimeoutError):
                finish(board)
            with self.assertRaises(FileExistsError):
                finish(board)
            self.s.jira.fields["status"] = done
            finish(board)
            self.assertEqual(http.return_value.request.call_count, 1)
            self.assertEqual(http.return_value.request.call_args.args[0], "POST")
            self.assertEqual(board.technical_owner(self.s.jira.fields), "tester")

    def test_legacy_rejection_blocks_child_before_any_new_work(self):
        import test_delivery
        ticket = test_delivery.DeliveryTests()
        self.addCleanup(ticket.doCleanups)
        ticket.setUp()
        ticket.tracker.items["issue"]["replies"] = [{"decision": "reject"}]
        ticket.checks.epic_children = {"issue": "demo-9"}
        self.assertEqual(ticket.scan()["outcomes"]["issue"]["state"], "held")
        self.assertFalse(ticket.worker.calls)

    def test_completed_child_retains_proceed_but_holds_rejection(self):
        tracker = runner.DeliveryJira(self.c)
        tracker.epics = self.b["epics"]
        tracker.reader._verify()
        self.s.jira.fields["status"] = dict(id="25", name="Technical completion", statusCategory={"key": "done"})
        reply = {"decision": "proceed"}
        with patch.object(tracker, "_history", return_value=(None, None, [reply])):
            self.assertEqual(tracker._issue("ABC-1")[0]["replies"], [reply])
            reply["decision"] = "reject"
            self.assertTrue(tracker._issue("ABC-1")[0]["held"])

    def test_restored_proof_requires_confirmed_withdrawal_for_fresh_reservation(self):
        tracker = runner.DeliveryJira(self.c)
        journal = self.s.root / "journal"
        board = Board(tracker, journal, lambda: True)
        fields = self.s.jira.fields
        known = dict(token="review", description=digest(fields["description"]))
        def cycle():
            return board.cycle("ABC-2", "102", fields, "worker", known)
        start = cycle()
        with patch("ai_squad.v2.epic_jira.HTTPSConnection") as http:
            http.return_value.getresponse.return_value.status = 204
            http.return_value.getresponse.return_value.read.return_value = b""
            def request():
                board.version = digest(["ABC-2", "102", "same-proof", cycle()])
                board.send(["102", "transition", "20", "22"], "POST", "issue/ABC-2/transitions", {})
            request()
            fields["status"] = self.s.jira.stage("22")
            board.version = digest(["withdraw", start, known["token"]])
            board.send(["102", "transition", "22", "20"], "POST", "issue/ABC-2/transitions", {})
            self.assertEqual(cycle(), start)
            with self.assertRaises(FileExistsError):
                request()
            fields["status"] = self.s.jira.stage("20")
            board = Board(tracker, journal, lambda: True)
            self.assertNotEqual(cycle(), start)
            request()
            with self.assertRaises(FileExistsError):
                request()
            self.assertEqual(http.return_value.request.call_count, 3)
