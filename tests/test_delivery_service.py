"""The supervisor uses real adapters with local child processes and isolated HTTP fixtures."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import test_delivery_jira as jira_fixture
import test_integration as git_fixture
from ai_squad.v2 import delivery_service as runner, integration, service
from ai_squad.v2.delivery_jira import DeliveryJira
from ai_squad.v2.live_ledger import Ledger


def write(path, value):
    path.write_text(json.dumps(value))
    path.chmod(0o600)


class Supervisor(unittest.TestCase):
    def setUp(self):
        local = TemporaryDirectory()
        self.addCleanup(local.cleanup)
        self.root = Path(local.name).resolve()
        self.state = self.root / "ABC"
        self.state.mkdir(mode=0o700)
        self.previous = Ledger(self.state, "ABC")
        self.jira = wire = jira_fixture.DeliveryJiraTests()
        self.addCleanup(wire.doCleanups)
        wire.setUp()
        wire.client.reader._verify()
        wire.client.writer._verify()
        self.github = git_fixture.Integration()
        self.github.setUp()
        remote = patch.object(integration, "_read", lambda path, _: self.github.responses[path])
        remote.start()
        self.addCleanup(remote.stop)
        keys = dict(project="ABC", repository="org/repo", generation="a" * 64)
        jira = dict(wire.config, **keys)
        jira["routes"]["ABC-1"].update(revision=git_fixture.BASE, question=None)
        github = dict(self.github.policy, **keys, credential="/fixture")
        engine = dict(keys, human="owner", coordinator="coord", max_repairs=1,
                      capacity=1, next_check_seconds=60, investigation_seconds=600)
        script = self.root / "worker"
        script.write_text(f"""#!{sys.executable} -I
import json, sys
for line in sys.stdin:
    request = json.loads(line)
    job, binding = request['job'], request['binding']
    action = job['action']
    result = dict(job, status='pass', evidence='fixture/' + job['id'], native_id=request['native_id'])
    if action == 'provision':
        result.update(binding=binding)
    else:
        result.update(session=binding['session'], lease=binding['lease'])
        if action == 'assess':
            result.update(status='fail')
        if action == 'repair':
            result.update(candidate='{git_fixture.HEAD}')
        if action == 'review':
            result.update(evidence='{git_fixture.URL}')
        if action == 'test':
            assert job['revision'] == '{git_fixture.FROZEN}'
            assert job['packet']['integration']['frozen'] == job['revision']
    print(json.dumps(result), flush=True)
    if action == 'retire':
        sys.exit(0)
""")
        script.chmod(0o700)
        profiles = [dict(worker=worker, principal=principal, capabilities=actions,
                         executable=str(script), sha256=service.file_hash(script))
                    for worker, principal, actions in [("worker", "author", ["assess", "repair"]),
                                                       ("review", "verifier", ["review"]),
                                                       ("test", "tester", ["test"])]]
        jira["roles"].update(review="worker", test="worker")
        worker = dict(keys, profiles=profiles, capacity=1, timeout=3, lease_seconds=20)
        queue = self.root / "legacy.sqlite"
        db = sqlite3.connect(queue)
        db.executescript("""
            CREATE TABLE metadata(key,value);
            CREATE TABLE operations(id,state,body,receipt,result);
            CREATE TABLE changes(event,item,pending);
            CREATE TABLE findings(subject,reason);
            INSERT INTO metadata VALUES ('project','{"project":"ABC"}');
        """)
        db.close()
        prd = self.root / "PRD.md"
        prd.write_text("Isolated approval fixture")
        engine["approval"] = service.file_hash(prd)
        approval = dict(path=str(prd), repository=keys["repository"], sha256=engine["approval"])
        write(self.root / "PRD.approval.json", approval)
        self.binding = dict(engine=engine, jira=jira, worker=worker, github=github,
                            gate={}, interlock={}, prd=approval, handover=approval,
                            queue=str(queue), checkpoint=runner.inspect_queue(queue)["checkpoint"],
                            predecessor=service.digest([]), holds=[],
                            watermark=DeliveryJira(jira).read()["watermark"])
        item = DeliveryJira(jira).read()["outcomes"][0]
        prior = dict(observation=service.digest(item), status="20", owner="worker", assignee="agents",
                     decision=dict(state="open", owner="worker", candidate=git_fixture.BASE,
                                   next_action="assess", operations=[
                         dict(action="provision", phase="assess", worker="worker",
                              revision=git_fixture.BASE, disposition="reserve"),
                         dict(action="project", phase=None, worker="tracker",
                              revision=git_fixture.BASE, disposition="reserve")]))
        self.binding["comparison"] = dict(keys, observed_at=100, archived_holds=[],
                                          watermark=self.binding["watermark"], items={"ABC-1": prior},
                                          checkpoint=self.binding["checkpoint"], predecessor=service.digest([]))
        self.registry = self.root / "registry.json"
        self.document = dict(capacity=1, projects={"ABC": self.binding})
        write(self.registry, self.document)
        self.grant = dict(keys, approval=engine["approval"], revision="b"*40,
                          package=service.package_id(), binding=service.digest(self.binding),
                          checkpoint=self.binding["checkpoint"], predecessor=self.binding["predecessor"],
                          decision="c"*64, evidence="d"*64)
        self.exclusive = True

        def check(tool, *args):
            if args == (str(prd),):
                return engine["approval"]
            self.assertEqual(args, ("ABC", keys["generation"]))
            return dict(self.grant, exclusive=self.exclusive)

        verifier = patch.object(service, "checked", check)
        verifier.start()
        self.addCleanup(verifier.stop)

    def prepare(self):
        self.folder = runner.initialize(self.state, self.binding)
        write(self.folder / "authorization.json", self.grant)

    def run_mode(self, mode="once", *, expected=0):
        with redirect_stdout(StringIO()) as result:
            code = runner.run(mode, self.registry)
        self.assertEqual(code, expected, result.getvalue())
        return json.loads(result.getvalue())

    def test_read_only_shadow_and_changed_watermark(self):
        before = set(self.root.rglob("*"))
        self.assertTrue(self.run_mode("shadow")["ABC"]["matches"])
        self.jira.fields["updated"] = "changed"
        self.assertFalse(self.run_mode("shadow", expected=1)["ABC"]["matches"])
        self.assertEqual(set(self.root.rglob("*")), before)
        self.assertEqual(self.jira.posts, [])

    def test_shadow_needs_independent_complete_matching_decisions(self):
        with patch.dict(self.binding, comparison={}):
            with self.assertRaises(ValueError):
                runner.shadow(self.state, self.binding)
        source = self.binding["comparison"]
        item = source["items"]["ABC-1"]
        for row, key, value in [
            (source, "watermark", "old"), (item, "observation", "old"), (item, "status", "21"),
            (item, "owner", "other"), (item["decision"], "candidate", "other"),
            (item["decision"]["operations"][0], "phase", "repair"),
            (item["decision"]["operations"][0], "disposition", "readback"),
            (item["decision"]["operations"][0], "worker", "other"),
        ]:
            with self.subTest(key=key), patch.dict(row, {key: value}):
                self.assertFalse(runner.shadow(self.state, self.binding)["matches"])
        self.assertFalse(self.jira.posts)

    def test_shadow_omissions_and_archived_holds_do_not_expand_scope(self):
        source = self.binding["comparison"]
        write(self.state / "last.json", {"ABC-2": "awaiting new evidence"})
        result = runner.shadow(self.state, self.binding)
        self.assertEqual(result["compared"], 2)
        self.assertEqual(result["differences"], {"ABC-2": ["missing route"]})
        self.binding["holds"] = self.binding["jira"]["holds"] = ["ABC-2"]
        self.binding["archived_holds"] = source["archived_holds"] = ["ABC-2"]
        self.assertTrue(runner.shadow(self.state, self.binding)["matches"])
        source["items"]["ABC-3"] = {}
        result = runner.shadow(self.state, self.binding)
        self.assertFalse(result["matches"])
        self.assertIn("ABC-3", result["differences"])
        self.assertEqual(self.jira.posts, [])

    def test_shadow_uses_engine_and_preserves_existing_reservations(self):
        with patch.object(runner._Preview, "_start_work", autospec=True,
                          return_value="worker capacity unavailable") as plan:
            result = runner.shadow(self.state, self.binding)
            self.assertTrue(plan.called)
            self.assertFalse(result["matches"])
        self.prepare()
        ledger = runner.DeliveryLedger(self.folder, "ABC", existing=True)
        pending = dict(project="ABC", id="unresolved", action="project", outcome="ABC-1",
                       criterion="test", revision=git_fixture.BASE, worker="tracker",
                       packet=dict(generation="a"*64, repository="org/repo", input_revision=git_fixture.BASE))
        self.assertTrue(ledger.reserve(pending))
        before = ledger.path.read_bytes()
        with (patch.object(DeliveryJira, "apply", side_effect=AssertionError),
              patch.object(runner.EphemeralWorker, "provision", side_effect=AssertionError)):
            result = runner.shadow(self.state, self.binding)
        self.assertFalse(result["matches"])
        op, = result["proposed"]["items"]["ABC-1"]["decision"]["operations"]
        self.assertEqual(op["disposition"], "readback")
        self.assertEqual(before, ledger.path.read_bytes())
        self.assertEqual(self.jira.posts, [])

    def test_shadow_route_without_authority_cannot_propose_effects(self):
        write(self.state / "last.json", {"ABC-1": "awaiting new evidence"})
        with self.assertRaises(ValueError):
            runner.propose(self.state, self.binding, 100)
        self.binding["jira"]["routes"]["ABC-1"]["authorized"] = False
        result = runner.propose(self.state, self.binding, 100)
        self.assertEqual(result["items"]["ABC-1"]["decision"]["operations"], [])
        self.assertEqual(result["items"]["ABC-1"]["decision"]["state"], "held")

    def test_delivery_supervisor_restart_full_loop_and_protected_acceptance(self):
        self.prepare()
        self.jira.lost = True
        self.run_mode(expected=1)
        self.jira.lost = False
        for _ in range(14):
            state = self.run_mode()["reports"]["ABC"]["states"]["ABC-1"]
            if state == "acceptance":
                break
        self.assertEqual(state, "acceptance")
        jobs = [job for job, _ in runner._rows(self.folder, "ABC")]
        for phase in ("assess", "repair", "review", "test"):
            self.assertEqual(sum(job["action"] == phase for job in jobs), 1)
        self.assertEqual(next(job["revision"] for job in jobs if job["action"] == "test"),
                         git_fixture.FROZEN)
        self.assertEqual(len({json.dumps(body) for body in self.jira.posts}), len(self.jira.posts))
        self.assertEqual(self.run_mode()["reports"]["ABC"]["reservations"], 0)
        self.assertEqual(runner._live(self.folder), 0)

    def test_supervisor_reconciles_split_edit_before_fenced_transition_and_comment(self):
        self.jira.oauth()
        self.jira.empty_screen = True
        self.jira.lost = True
        jira = self.binding["jira"]
        del jira["write_credential"]
        jira["routes"]["ABC-1"]["question"] = jira_fixture.QUESTION
        page = DeliveryJira(jira).read()
        prior = self.binding["comparison"]
        prior["watermark"] = self.binding["watermark"] = page["watermark"]
        item = prior["items"]["ABC-1"]
        item["observation"] = service.digest(page["outcomes"][0])
        item["decision"].update(state="decision", owner="owner", next_action="human reply")
        item["decision"]["operations"].pop(0)
        write(self.registry, self.document)
        self.grant["binding"] = service.digest(self.binding)
        self.assertTrue(self.run_mode("shadow")["ABC"]["matches"])
        self.prepare()
        self.run_mode(expected=1)
        self.assertEqual(len(self.jira.posts), 1)
        self.assertIn("fields", self.jira.posts[0])
        self.jira.lost = False
        self.exclusive = False
        self.run_mode(expected=1)
        self.assertEqual(len(self.jira.posts), 1)
        self.exclusive = True
        report = self.run_mode()["reports"]["ABC"]
        self.assertEqual(report["reconciled"], 1)
        self.assertIn("transition", self.jira.posts[1])
        self.assertIn("commentBody", self.jira.posts[2])
        self.assertEqual(self.run_mode()["reports"]["ABC"]["reservations"], 0)
        self.assertEqual(len(self.jira.posts), 3)

    def test_revocation_after_reservation_never_launches_or_retries(self):
        self.prepare()
        provision = runner._Workers.provision

        def revoke(worker, job):
            self.exclusive = False
            return provision(worker, job)

        with patch.object(runner._Workers, "provision", revoke):
            self.run_mode(expected=1)
        self.assertEqual(self.jira.posts, [])
        self.exclusive = True
        self.assertFalse(self.run_mode()["reports"]["ABC"]["sent"])
        rows = runner._rows(self.folder, "ABC")
        self.assertEqual([r for job, r in rows if job["action"] == "provision"], [None])
        self.assertEqual(runner._live(self.folder), 0)

    def test_failed_peer_leases_count_but_scan_continues_after_release(self):
        self.prepare()
        peer = deepcopy(self.binding)
        for key in ("engine", "jira", "worker", "github"):
            peer[key].update(project="AAA", repository="other/repo", generation="f"*64)
        peer_state = self.root / "AAA"
        peer_state.mkdir(mode=0o700)
        other = runner.initialize(peer_state, peer)
        # The peer has no grant. Its outstanding lease must still count.
        self.document["projects"]["AAA"] = peer
        write(self.registry, self.document)
        db = sqlite3.connect(other / "leases.sqlite3")
        self.addCleanup(db.close)
        with db:
            db.execute("INSERT INTO leases(id, principal, live) VALUES ('busy','fixture',1)")
        blocked = self.run_mode(expected=1)
        self.assertIn("AAA", blocked["errors"])
        self.assertFalse(blocked["reports"]["ABC"]["sent"])
        with db:
            db.execute("UPDATE leases SET live=0")
        self.assertTrue(self.run_mode(expected=1)["reports"]["ABC"]["sent"])
        self.run_mode(expected=1)
        self.run_mode(expected=1)
        self.assertEqual(runner._live(self.folder), 0)

    def test_existing_writer_missing_journal_and_revoked_authority(self):
        self.prepare()
        with service.ownership(self.root):
            with self.assertRaises(BlockingIOError):
                self.run_mode()
        with service.ownership(self.state, "writer.lock"):
            self.run_mode(expected=1)
        self.exclusive = False
        self.run_mode(expected=1)
        self.exclusive = True
        (self.folder / "leases.sqlite3").unlink()
        self.run_mode(expected=1)
        self.assertFalse((self.folder / "leases.sqlite3").exists())
        self.assertEqual(runner._rows(self.folder, "ABC"), [])
        self.assertEqual(self.jira.posts, [])

    def test_stale_grant_changed_predecessor_or_stop(self):
        self.prepare()
        write(self.folder / "authorization.json", dict(self.grant, generation="c"*64))
        self.run_mode(expected=1)
        write(self.folder / "authorization.json", self.grant)
        (self.folder / "stop").touch()
        self.run_mode(expected=1)
        (self.folder / "stop").unlink()
        job = dict(id="run", project="ABC", outcome="ABC-1", criterion="one", revision="base",
                   action="assess", worker="worker", packet={})
        self.previous.reserve(job)
        self.run_mode(expected=1)
        self.binding["predecessor"] = service.digest(self.previous.rows())
        with self.assertRaises(ValueError):
            runner.shadow(self.state, self.binding)
        self.assertEqual(self.jira.posts, [])

    def test_hold_survives_unenrollment_and_reenrollment(self):
        older = deepcopy(self.binding)
        for key in ("engine", "jira", "worker", "github"):
            older[key]["generation"] = "e"*64
        older["holds"] = older["jira"]["holds"] = ["ABC-1"]
        older["jira"]["routes"] = {}
        runner.initialize(self.state, older)
        self.binding["history"], _ = runner.history(self.state, self.binding)
        with self.assertRaises(ValueError):
            runner.shadow(self.state, self.binding)
        self.assertEqual(self.jira.posts, [])
