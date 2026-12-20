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

    def enrolled_intake(self, *, material="content", blocked=False):
        engine, route = self.binding["engine"], self.binding["jira"]["routes"]["ABC-1"]
        sentence = "Verify the exact tested revision before presenting evidence."
        if material == "criterion":
            prd = Path(self.binding["prd"]["path"])
            prd.write_text("# Fixture approval\n\n- " + sentence + " Preserve open holds.\n")
            engine["approval"] = service.file_hash(prd)
            self.binding["prd"]["sha256"] = engine["approval"]
            write(prd.with_name("PRD.approval.json"), self.binding["prd"])
            self.grant["approval"] = engine["approval"]
            route["expected"] = sentence
            self.binding["watermark"] = DeliveryJira(self.binding["jira"]).read()["watermark"]
        artifact = self.root / "material"
        artifact.write_bytes(b"genuinely changed expected input")
        prior = dict(id=route["id"], worker="worker", criterion="earlier",
                     approval=self.binding["prd"], instruction="offline check",
                     pins={str(artifact): "8" * 64}, blocked=blocked)
        ident = service.digest(["ABC", route["id"], "old-trigger", "assess"])
        job = dict(project="ABC", outcome="ABC-1", action="assess", worker="worker",
                   criterion="earlier", revision="9" * 64, id=ident,
                   packet=dict(issue=route["id"], operation="assess", trigger="old-trigger",
                               instruction=prior["instruction"], binding=service.digest(prior)))
        receipt = dict(job, status="pass", native_id="old-turn", evidence="fixture evidence")
        text = (f"Evidence check · earlier — confirmed. Existing restrictions remain in effect. "
                f"Evidence {service.digest(receipt)[:20]} · {ident[:20]}")
        comment = dict(job, id=service.digest(["ABC", ident, "comment"]), action="comment",
                       packet=dict(text=text, source=ident, issue=route["id"]))
        report = dict(comment, status="pass", native_id="old-comment", evidence="fixture comment")
        for operation, result in ((job, receipt), (comment, report)):
            self.assertTrue(self.previous.reserve(operation))
            self.assertTrue(self.previous.observe(operation, result))
        write(self.state / "last.json", {"ABC-1": "awaiting new evidence"})
        plan = self.root / "plan.json"
        data = {field: engine[field] for field in ("project", "repository", "approval", "generation")}
        data.update(key="ABC-1", issue=route["id"], prior_route=prior, assessment=ident,
                    assessment_receipt=service.digest(receipt), report_receipt=service.digest(report),
                    material=dict(kind="content", path=str(artifact), sha256=service.file_hash(artifact)),
                    **{key: route[key] for key in ("criterion", "expected", "revision")})
        if material == "criterion":
            data["material"] = dict(kind="criterion", sentence=sentence)
        write(plan, data)
        self.binding["intake"] = {"ABC-1": dict(path=str(plan), sha256=service.file_hash(plan))}
        self.binding["predecessor"] = service.digest(self.previous.rows())
        self.binding["comparison"]["predecessor"] = self.binding["predecessor"]
        self.grant.update(binding=service.digest(self.binding), predecessor=self.binding["predecessor"])
        write(self.registry, self.document)
        return artifact, plan, data, job

    def test_intake_settled_assessment_starts_one_distinct_assignment(self):
        _, _, _, prior = self.enrolled_intake()
        self.binding["comparison"]["items"]["ABC-1"]["decision"]["operations"] = []
        self.grant["binding"] = service.digest(self.binding)
        write(self.registry, self.document)
        shadow = self.run_mode("shadow", expected=1)["ABC"]
        self.assertIn("decision", shadow["differences"]["ABC-1"])
        self.assertFalse(self.jira.posts)
        self.prepare()
        self.run_mode()
        self.run_mode()
        rows = runner._rows(self.folder, "ABC")
        [assignment] = [job for job, _ in rows if job["action"] == "assess"]
        self.assertNotEqual(assignment["id"], prior["id"])
        self.assertEqual(assignment["revision"], git_fixture.BASE)
        self.run_mode()
        self.assertEqual([job for job, _ in runner._rows(self.folder, "ABC")
                          if job["action"] == "assess"], [assignment])

    def test_intake_invalid_evidence_holds_route_and_dependent_only(self):
        artifact, plan, original, _ = self.enrolled_intake()
        route = self.binding["jira"]["routes"]["ABC-1"]
        self.binding["jira"]["routes"].update(
            {"ABC-2": {**route, "id": "102", "dependencies": {"ABC-1": []}},
             "ABC-3": {**route, "id": "103"}},
        )
        previous = self.previous.rows()
        for field, invalid in (("issue", "999"), ("assessment_receipt", "0" * 64),
                               ("report_receipt", "0" * 64), ("expected", "renamed")):
            write(plan, {**original, field: invalid})
            self.binding["intake"]["ABC-1"]["sha256"] = service.file_hash(plan)
            self.assertEqual(runner._intake_holds(self.state, self.binding, previous),
                             {"ABC-1", "ABC-2"})
        write(plan, original)
        self.binding["intake"]["ABC-1"]["sha256"] = service.file_hash(plan)
        self.assertEqual(runner._intake_holds(self.state, self.binding, previous), set())
        artifact.write_bytes(b"changed after preparation")
        self.assertEqual(runner._intake_holds(self.state, self.binding, previous),
                         {"ABC-1", "ABC-2"})

    def test_intake_changed_bytes_at_admission_send_nothing(self):
        artifact, _, _, _ = self.enrolled_intake()
        self.prepare()
        artifact.write_bytes(b"drift after the pinned comparison")
        report = self.run_mode()["reports"]["ABC"]
        self.assertEqual(report["states"]["ABC-1"], "held")
        self.assertFalse(report["sent"])
        self.assertFalse(self.jira.posts)
        self.assertFalse(any(job["action"] in ("provision", "assess", "project")
                             for job, _ in runner._rows(self.folder, "ABC")))

    def test_intake_criterion_from_prd_accepts_original_operator_instruction(self):
        _, plan, original, legacy = self.enrolled_intake(material="criterion")
        self.assertNotIn("expected", original["prior_route"])
        self.assertNotIn(legacy["packet"]["instruction"], Path(self.binding["prd"]["path"]).read_text())
        previous = self.previous.rows()
        self.assertEqual(runner._intake_holds(self.state, self.binding, previous), set())
        self.prepare()
        self.run_mode()
        self.run_mode()
        [assignment] = [job for job, _ in runner._rows(self.folder, "ABC") if job["action"] == "assess"]
        self.assertEqual(assignment["packet"]["expected"], original["expected"])
        self.assertNotEqual(assignment["id"], legacy["id"])
        self.assertEqual(service.file_hash(plan), self.binding["intake"]["ABC-1"]["sha256"])

    def test_intake_criterion_rechecked_after_reservation_at_effect_boundary(self):
        self.enrolled_intake(material="criterion")
        self.prepare()
        original = runner._Workers.provision

        def revoked(worker, job):
            (self.state / "last.json").unlink()
            return original(worker, job)

        with patch.object(runner._Workers, "provision", revoked):
            self.run_mode(expected=1)
        self.assertEqual(runner._live(self.folder), 0)
        self.assertFalse(self.jira.posts)
        rows = runner._rows(self.folder, "ABC")
        self.assertEqual([(job["action"], receipt) for job, receipt in rows
                          if job["action"] == "provision"], [("provision", None)])

    def test_intake_criterion_rejects_renames_partial_and_prd_drift(self):
        _, plan, original, _ = self.enrolled_intake(material="criterion")
        previous = self.previous.rows()
        route = self.binding["jira"]["routes"]["ABC-1"]
        for criterion, expected, sentence in (
            ("Earlier", original["expected"], original["expected"]),
            ("earlier", original["expected"], original["expected"]),
            (" test ", original["expected"], original["expected"]),
            ("", original["expected"], original["expected"]),
            ("test", "exact tested revision before presenting evidence.",
             "exact tested revision before presenting evidence."),
            ("test", "Preserve open holds.", original["expected"]),
            ("test", original["expected"] + " Preserve open holds.",
             original["expected"] + " Preserve open holds."),
        ):
            with self.subTest(criterion=criterion, expected=expected):
                route.update(criterion=criterion, expected=expected)
                write(plan, {**original, "criterion": criterion, "expected": expected,
                             "material": {"kind": "criterion", "sentence": sentence}})
                self.binding["intake"]["ABC-1"]["sha256"] = service.file_hash(plan)
                self.assertEqual(runner._intake_holds(self.state, self.binding, previous), {"ABC-1"})
        route.update(criterion=original["criterion"], expected=original["expected"])
        write(plan, original)
        self.binding["intake"]["ABC-1"]["sha256"] = service.file_hash(plan)
        route["blocked"] = True
        self.assertEqual(runner._intake_holds(self.state, self.binding, previous), {"ABC-1"})
        route.pop("blocked")
        original_approval = self.binding["prd"]
        self.binding["prd"] = {**original_approval, "sha256": "4" * 64}
        self.assertEqual(runner._intake_holds(self.state, self.binding, previous), {"ABC-1"})
        self.binding["prd"] = original_approval
        Path(original_approval["path"]).write_text("Changed PRD")
        self.assertEqual(runner._intake_holds(self.state, self.binding, previous), {"ABC-1"})

    def test_intake_criterion_preserves_blocked_predecessor(self):
        self.enrolled_intake(material="criterion", blocked=True)
        self.assertEqual(runner._intake_holds(self.state, self.binding, self.previous.rows()), {"ABC-1"})

    def check_diagnostic_follow_up(self, status):
        self.enrolled_intake(material="criterion")
        self.binding["engine"]["diagnostics"] = ["ABC-1"]
        if status == "pass":
            profiles = self.binding["worker"]["profiles"]
            executable = Path(profiles[0]["executable"])
            executable.write_text(executable.read_text().replace(
                "result.update(status='fail')", "result.update(status='pass')",
            ))
            for profile in profiles:
                profile["sha256"] = service.file_hash(executable)
        self.grant["binding"] = service.digest(self.binding)
        write(self.registry, self.document)
        self.prepare()
        for _ in range(6):
            result = self.run_mode()["reports"]["ABC"]
            if result["states"]["ABC-1"] == "investigation":
                break
        self.assertEqual(result["states"]["ABC-1"], "investigation")
        rows = runner._rows(self.folder, "ABC")
        self.assertEqual([job["action"] for job, _ in rows
                          if job["action"] in ("provision", "assess", "retire", "repair", "review", "test")],
                         ["provision", "assess", "retire"])
        [assessment] = [receipt for job, receipt in rows if job["action"] == "assess"]
        self.assertEqual(assessment["status"], status)
        projection = DeliveryJira(self.binding["jira"]).read()["outcomes"][0]["projection"]
        self.assertEqual(projection["last_result"], assessment["evidence"])
        self.assertEqual(projection["owner"], "coord")
        self.assertEqual(projection["next_action"], f"diagnostic {status}: technical follow-up")
        self.assertIsNone(projection["question"])
        self.assertGreater(projection["deadline"], projection["next_check"])
        writes = len(self.jira.posts)
        self.assertEqual(self.run_mode()["reports"]["ABC"]["reservations"], 0)
        self.assertEqual(runner._rows(self.folder, "ABC"), rows)
        self.assertEqual(len(self.jira.posts), writes)

    def test_intake_pass_diagnostic_has_no_product_acceptance(self):
        self.check_diagnostic_follow_up("pass")

    def test_intake_fail_diagnostic_has_no_repair_authority(self):
        self.check_diagnostic_follow_up("fail")

    def renamed_issue(self, *, intake=True):
        self.enrolled_intake()
        if not intake:
            del self.binding["intake"]
        routes = self.binding["jira"]["routes"]
        routes["ABC-8"] = routes.pop("ABC-1")

        def renamed(host, path, auth=None):
            result = self.jira.get(host, path, auth)
            if result.get("id") == "101" and result.get("key") == "ABC-1":
                return dict(result, key="ABC-8")
            return result

        jira_read = patch.object(jira_fixture.cloud, "_get", renamed)
        jira_read.start()
        self.addCleanup(jira_read.stop)
        self.binding["watermark"] = DeliveryJira(self.binding["jira"]).read()["watermark"]
        self.grant["binding"] = service.digest(self.binding)
        write(self.registry, self.document)

    def test_intake_immutable_rename_is_held_in_shadow_live_scan_and_restart(self):
        self.renamed_issue()
        proposal = runner.shadow(self.state, self.binding)
        view = proposal["proposed"]["items"]["ABC-8"]["decision"]
        self.assertEqual((view["state"], view["operations"]), ("held", []))
        self.assertFalse(proposal["matches"])
        self.prepare()
        for _ in range(2):
            report = self.run_mode()["reports"]["ABC"]
            self.assertEqual(report["states"], {"ABC-8": "held"})
            self.assertEqual(report["reservations"], 0)
        self.assertFalse(self.jira.posts)
        self.assertFalse(runner._live(self.folder))

    def test_legacy_ledger_id_still_fences_renamed_issue(self):
        self.renamed_issue(intake=False)
        self.assertNotIn("intake", self.binding)
        self.assertNotIn("predecessor_issues", self.binding)
        view = runner.shadow(self.state, self.binding)["proposed"]["items"]["ABC-8"]["decision"]
        self.assertEqual((view["state"], view["operations"]), ("held", []))
        self.prepare()
        for _ in range(2):
            report = self.run_mode()["reports"]["ABC"]
            self.assertEqual(report["states"], {"ABC-8": "held"})
            self.assertEqual(report["reservations"], 0)
        self.assertFalse(self.jira.posts)

    def test_intake_duplicate_current_id_rejected_before_admission_and_shadow(self):
        self.enrolled_intake()
        routes = self.binding["jira"]["routes"]
        routes["ABC-8"] = deepcopy(routes["ABC-1"])
        self.grant["binding"] = service.digest(self.binding)
        write(self.registry, self.document)
        self.prepare()
        with self.assertRaisesRegex(ValueError, "duplicate or invalid current issue identity"):
            runner.shadow(self.state, self.binding)
        for _ in range(2):
            self.run_mode(expected=1)
        self.assertFalse(self.jira.posts)
        self.assertEqual(runner._rows(self.folder, "ABC"), [])

    def test_intake_native_rename_after_reservation_prevents_worker_start(self):
        self.enrolled_intake()
        self.prepare()
        original = runner._Workers.provision

        def rename_at_boundary(worker, job):
            def renamed(host, path, auth=None):
                result = self.jira.get(host, path, auth)
                if result.get("id") == "101" and result.get("key") == "ABC-1":
                    return dict(result, key="ABC-8")
                return result
            with patch.object(jira_fixture.cloud, "_get", renamed):
                return original(worker, job)

        with patch.object(runner._Workers, "provision", rename_at_boundary):
            self.run_mode(expected=1)
        self.assertFalse(runner._live(self.folder))
        [provision] = [(job, receipt) for job, receipt in runner._rows(self.folder, "ABC")
                       if job["action"] == "provision"]
        self.assertIsNone(provision[1])

    def test_intake_key_only_hold_requires_pin_and_follows_immutable_issue(self):
        write(self.state / "last.json", {"ABC-8": "held"})
        self.binding["holds"] = self.binding["jira"]["holds"] = ["ABC-8"]
        self.binding["predecessor_issues"] = {}
        with self.assertRaisesRegex(ValueError, "unresolved predecessor issue identity"):
            runner._verify(self.state, self.binding)
        self.binding["predecessor_issues"] = {"ABC-8": "101"}
        self.assertEqual(runner._verify(self.state, self.binding), {"ABC-1"})

    def test_archived_only_hold_fences_current_alias_without_predecessor_rows(self):
        self.assertFalse((self.state / "last.json").exists())
        self.assertFalse(self.previous.rows())
        self.binding["holds"] = self.binding["jira"]["holds"] = ["ABC-8"]
        self.binding["archived_holds"] = self.binding["comparison"]["archived_holds"] = ["ABC-8"]
        self.binding["predecessor_issues"] = {}
        with self.assertRaisesRegex(ValueError, "unresolved predecessor issue identity"):
            runner._verify(self.state, self.binding)
        self.binding["predecessor_issues"] = {"ABC-8": "101"}
        self.grant["binding"] = service.digest(self.binding)
        write(self.registry, self.document)
        shadow = runner.shadow(self.state, self.binding)
        self.assertEqual(shadow["proposed"]["items"]["ABC-1"]["decision"]["state"], "held")
        self.assertFalse(shadow["matches"])
        self.prepare()
        for _ in range(2):
            report = self.run_mode()["reports"]["ABC"]
            self.assertEqual(report["states"], {"ABC-1": "held"})
            self.assertEqual(report["reservations"], 0)
        self.assertFalse(self.jira.posts)
        self.assertFalse(runner._live(self.folder))

    def test_declared_hold_with_distinct_id_leaves_non_intake_route_unchanged(self):
        self.binding["holds"] = self.binding["jira"]["holds"] = ["ABC-8"]
        self.binding["predecessor_issues"] = {"ABC-8": "108"}
        proposed = runner.propose(self.state, self.binding, 100)["items"]["ABC-1"]
        self.assertEqual(proposed["decision"], self.binding["comparison"]["items"]["ABC-1"]["decision"])

    def test_legacy_archive_only_hold_without_identity_pin(self):
        self.assertFalse(self.previous.rows())
        self.assertFalse((self.state / "last.json").exists())
        self.binding["holds"] = self.binding["jira"]["holds"] = ["ABC-8"]
        self.binding["archived_holds"] = self.binding["comparison"]["archived_holds"] = ["ABC-8"]
        self.assertTrue(runner.shadow(self.state, self.binding)["matches"])
        self.grant["binding"] = service.digest(self.binding)
        write(self.registry, self.document)
        self.prepare()
        self.assertTrue(self.run_mode()["reports"]["ABC"]["sent"])

    def test_strict_identity_opt_in_rejects_malformed_bindings(self):
        for key, value in (("intake", None), ("intake", {"FOREIGN-1": {}}),
                           ("predecessor_issues", None),
                           ("predecessor_issues", {"ABC-1": "101"}),
                           ("predecessor_issues", {"ABC-8": "not-an-id"})):
            with self.subTest(key=key, value=value), patch.dict(self.binding, {key: value}):
                with self.assertRaises(ValueError):
                    runner._verify(self.state, self.binding)
        self.binding["holds"] = self.binding["jira"]["holds"] = ["ABC-8"]
        self.binding["archived_holds"] = ["ABC-8"]
        with patch.dict(self.binding, {"intake": {}}):
            with self.assertRaisesRegex(ValueError, "unresolved predecessor issue identity"):
                runner._verify(self.state, self.binding)

    def prepare_successor(self):
        sentence = "Verify the exact tested revision before presenting evidence."
        prd = Path(self.binding["prd"]["path"])
        prd.write_text("# Approved fixture\n\n" + sentence + "\n")
        approval = service.file_hash(prd)
        self.binding["engine"]["approval"] = self.grant["approval"] = approval
        self.binding["prd"]["sha256"] = approval
        write(prd.with_name("PRD.approval.json"), self.binding["prd"])
        self.binding["engine"]["diagnostics"] = ["ABC-1"]
        self.grant["binding"] = service.digest(self.binding)
        write(self.registry, self.document)
        self.prepare()
        for _ in range(6):
            if self.run_mode()["reports"]["ABC"]["states"]["ABC-1"] == "investigation":
                break
        old = self.folder
        rows = runner._rows(old, "ABC")
        manifest = service.private(old / "manifest.json")
        archive = self.root / "archived-registry.json"
        write(archive, self.document)
        original = deepcopy(self.binding)
        previous = {job["action"]: receipt for job, receipt in rows}
        self.assertEqual(previous["project"]["observed"]["projection"]["state"], "investigation")
        generation = "f" * 64
        for section in ("engine", "jira", "worker", "github"):
            self.binding[section]["generation"] = generation
        self.binding["engine"].pop("diagnostics")
        route = self.binding["jira"]["routes"]["ABC-1"]
        route.update(criterion="full-outcome", expected=sentence)
        old_generation = original["engine"]["generation"]
        plan = {name: self.binding["engine"][name] for name in
                ("project", "repository", "generation", "approval")}
        plan.update(key="ABC-1", issue=route["id"], prior_generation=old_generation,
                    registry=dict(path=str(archive), sha256=service.file_hash(archive)),
                    prior_binding=service.digest(original), history=service.digest([manifest, rows]),
                    assessment=service.digest(previous["assess"]), retirement=service.digest(previous["retire"]),
                    report=service.digest(previous["project"]), revision=route["revision"],
                    criterion=route["criterion"], expected=sentence,
                    material=dict(kind="criterion", sentence=sentence))
        path = self.root / "successor.json"
        write(path, plan)
        self.binding["successors"] = {"ABC-1": dict(path=str(path), sha256=service.file_hash(path))}
        self.binding["predecessor_issues"] = {"ABC-1": route["id"]}
        self.binding["history"], _ = runner.history(self.state, self.binding)
        blocked, bridges = runner._verification(self.state, self.binding)
        self.assertEqual(blocked, set())
        self.assertIn("ABC-1", bridges)
        self.binding["watermark"] = DeliveryJira(self.binding["jira"], predecessors=bridges).read()["watermark"]
        self.grant.update(generation=generation, binding=service.digest(self.binding))
        write(self.registry, self.document)

        def check(tool, *args):
            if args == (str(prd),):
                return approval
            self.assertEqual(args, ("ABC", generation))
            return dict(self.grant, exclusive=True)

        verifier = patch.object(service, "checked", check)
        verifier.start()
        self.addCleanup(verifier.stop)
        return old, rows, path

    def test_rejected_publication_repairs_again_from_pinned_base_and_retests_once(self):
        self.binding["engine"]["max_repairs"] = 2
        script = self.root / "worker"
        code = script.read_text().replace("result.update(candidate=", """result.update(candidate='7'*40 if job['packet']['attempt']==1 else """)
        code = code.replace("if action == 'review':", """if action == 'review' and job['packet']['attempt']==1:
            result.update(status='fail', evidence='review/finding')
        elif action == 'review':""")
        script.write_text(code)
        for p in self.binding["worker"]["profiles"]:
            p["sha256"] = service.file_hash(script)
        self.grant["binding"] = service.digest(self.binding)
        write(self.registry, self.document)
        self.prepare()
        sent = []

        class Publisher:
            def ready(adapter, job):
                return True

            def submit(adapter, job, current):
                if not current():
                    raise ValueError("revoked")
                sent.append(job)
                return dict(job, status="pass", native_id=str(len(sent)), evidence="fixture/pr/" + str(len(sent)))

        with patch.object(runner._Checks, "publish", Publisher(), create=True):
            for _ in range(30):
                result = self.run_mode()["reports"]["ABC"]
                if result["states"]["ABC-1"] == "acceptance":
                    break
            self.assertEqual(result["states"]["ABC-1"], "acceptance")
            self.assertEqual(self.run_mode()["reports"]["ABC"]["reservations"], 0)

        self.assertEqual([row["revision"] for row in sent], ["7"*40, git_fixture.HEAD])
        for row in sent:
            self.assertEqual(row["packet"]["repair"]["revision"], git_fixture.BASE)
        packet = sent[1]["packet"]["repair"]["packet"]
        self.assertIn("7"*40, packet["exclude_revisions"])
        self.assertIn("review/finding", packet["references"])
        self.assertIn("fixture/pr/1", packet["references"])
        rows = runner._rows(self.folder, "ABC")
        self.assertEqual([r["status"] for j, r in rows if j["action"] == "review"], ["fail", "pass"])
        self.assertEqual([j["revision"] for j, _ in rows if j["action"] == "test"], [git_fixture.FROZEN])

    def test_successor_runs_normal_full_outcome_after_retired_diagnostic(self):
        old, rows, _ = self.prepare_successor()
        old_posts = len(self.jira.posts)
        proposal = runner.propose(self.state, self.binding, 100)
        self.assertEqual(proposal["items"]["ABC-1"]["decision"]["next_action"], "assess")
        self.assertEqual(len(self.jira.posts), old_posts)
        self.prepare()
        for _ in range(16):
            result = self.run_mode()["reports"]["ABC"]
            if result["states"]["ABC-1"] == "acceptance":
                break
        self.assertEqual(result["states"]["ABC-1"], "acceptance")
        self.assertEqual(runner._rows(old, "ABC"), rows)
        current = runner._rows(self.folder, "ABC")
        self.assertEqual([job["action"] for job, _ in current
                          if job["action"] in ("assess", "repair", "review", "test")],
                         ["assess", "repair", "review", "test"])
        self.assertEqual(self.run_mode()["reports"]["ABC"]["reservations"], 0)

    def test_successor_and_foreign_peer_are_isolated_in_one_broker_cycle(self):
        self.prepare_successor()
        self.prepare()
        peer = deepcopy(self.binding)
        for section in ("engine", "jira", "worker", "github"):
            peer[section].update(project="AAA", repository="foreign/repo", generation="e" * 64)
        peer_state = self.root / "AAA"
        peer_state.mkdir(mode=0o700)
        runner.initialize(peer_state, peer, historical=True)
        self.document["projects"]["AAA"] = peer
        write(self.registry, self.document)
        result = self.run_mode(expected=1)
        self.assertIn("AAA", result["errors"])
        self.assertTrue(result["reports"]["ABC"]["sent"])
        self.assertEqual(runner._live(peer_state / ("delivery-" + "e" * 64)), 0)

    def test_successor_edited_or_missing_signed_history_is_held(self):
        _, _, _ = self.prepare_successor()
        count = len(self.jira.posts)
        self.prepare()
        old = deepcopy(self.jira.history)
        for history in (old[:-1], [{**old[0], "updated": "edited"}, *old[1:]]):
            with self.subTest(history=history):
                self.jira.history = history
                report = self.run_mode(expected=1)["reports"]["ABC"]
                self.assertFalse(report["sent"])
                self.assertEqual(len(self.jira.posts), count)
        self.assertEqual(runner._live(self.folder), 0)

    def test_successor_archived_markers_cannot_supply_native_reply_or_receipt(self):
        _, rows, _ = self.prepare_successor()
        self.jira.comment("owner", jira_fixture.jira._body("accept old-question old-revision"))
        _, bridges = runner._verification(self.state, self.binding)
        tracker = DeliveryJira(self.binding["jira"], predecessors=bridges)
        [item] = tracker.read()["outcomes"]
        self.assertIsNone(item["projection"])
        self.assertEqual(item["replies"], [])
        prior = next(job for job, _ in rows if job["action"] == "project")
        with self.assertRaises(ValueError):
            tracker.readback(prior)

    def test_successor_changed_pin_at_effect_boundary_never_starts(self):
        _, _, plan = self.prepare_successor()
        self.prepare()
        provision = runner._Workers.provision

        def change(worker, job):
            plan.write_bytes(plan.read_bytes() + b" ")
            return provision(worker, job)

        with patch.object(runner._Workers, "provision", change):
            self.run_mode(expected=1)
        self.assertEqual(runner._live(self.folder), 0)

    def prepare(self):
        self.folder = runner.initialize(self.state, self.binding, historical=True)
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
        self.binding["predecessor_issues"] = {"ABC-1": "101"}
        result = runner.propose(self.state, self.binding, 100)
        self.assertEqual(result["items"]["ABC-1"]["decision"]["operations"], [])
        self.assertEqual(result["items"]["ABC-1"]["decision"]["state"], "held")

    def test_revoked_at_send(self):
        jira = self.binding["jira"]
        jira["routes"]["ABC-1"]["question"] = jira_fixture.QUESTION
        self.binding["watermark"] = DeliveryJira(jira).read()["watermark"]
        self.grant["binding"] = service.digest(self.binding)
        write(self.registry, self.document)
        self.prepare()
        self.run_mode()
        self.jira.comment("owner", jira_fixture.jira._body("proceed q1 " + git_fixture.BASE))
        self.run_mode()
        original = runner._Workers.send
        attempts = []

        def revoke(worker, job, packet):
            attempts.append(job["action"])
            self.jira.history[:] = [x for x in self.jira.history if x["author"]["accountId"] != "owner"]
            self.jira.fields["updated"] = "revoked"
            return original(worker, job, packet)

        with patch.object(runner._Workers, "send", revoke):
            report = runner._scan(self.registry, self.document, "ABC", 1)
            self.assertEqual(attempts, ["assess"])
            self.assertFalse(DeliveryJira(jira).read()["outcomes"][0]["replies"])
            self.assertTrue(report["errors"])
            runner._scan(self.registry, self.document, "ABC", 1)
        self.assertEqual(attempts, ["assess"])
        self.assertEqual([r for j, r in runner._rows(self.folder, "ABC") if j["action"] == "assess"], [None])

    def test_unchanged_assessment_reaches_acceptance(self):
        fixture = self.root / "worker"
        fixture.write_text(fixture.read_text().replace("result.update(status='fail')", "result.update(status='pass')"))
        for profile in self.binding["worker"]["profiles"]:
            profile["sha256"] = service.file_hash(fixture)
        write(self.registry, self.document)
        self.grant["binding"] = service.digest(self.binding)
        self.prepare()
        for _ in range(5):
            self.run_mode()
        jira = DeliveryJira(self.binding["jira"])
        view = jira.read()["outcomes"][0]["projection"]
        self.assertEqual(view["state"], "acceptance")
        self.assertEqual(view["candidate"], git_fixture.BASE)
        reply = "accept " + view["question"]["id"] + " " + git_fixture.BASE
        self.jira.comment("owner", jira_fixture.jira._body(reply))
        self.run_mode()
        self.assertEqual(jira.read()["outcomes"][0]["projection"]["state"], "accepted")
        self.assertEqual(self.run_mode()["reports"]["ABC"]["reservations"], 0)
        work = [j["action"] for j, _ in runner._rows(self.folder, "ABC")
                if j["action"] in ("assess", "repair", "review", "test")]
        self.assertEqual(work, ["assess"])

    def test_split_acceptance_revalidates_ci(self):
        self.jira.oauth()
        self.jira.empty_screen = self.jira.lost = True
        del self.binding["jira"]["write_credential"]
        write(self.registry, self.document)
        self.grant["binding"] = service.digest(self.binding)
        self.prepare()

        def cycle():
            return runner._scan(self.registry, self.document, "ABC", 1)

        for _ in range(14):
            if cycle()["states"].get("ABC-1") == "acceptance":
                break
        else:
            self.fail("never scheduled acceptance")
        self.jira.lost = False
        checks = self.github.responses[git_fixture.runs(git_fixture.FROZEN)]["check_runs"]
        checks[0]["conclusion"] = "failure"
        count = len(self.jira.posts)
        for _ in range(2):
            self.assertEqual(cycle()["states"]["ABC-1"], "held")
            self.assertEqual(len(self.jira.posts), count)
        checks[0]["conclusion"] = "success"
        self.assertEqual(cycle()["states"]["ABC-1"], "acceptance")
        self.assertEqual(len(self.jira.posts), count + 2)
        cycle()
        self.assertEqual(len(self.jira.posts), count + 2)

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
        other = runner.initialize(peer_state, peer, historical=True)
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
        runner.initialize(self.state, older, historical=True)
        self.binding["history"], _ = runner.history(self.state, self.binding)
        with self.assertRaises(ValueError):
            runner.shadow(self.state, self.binding)
        self.assertEqual(self.jira.posts, [])
