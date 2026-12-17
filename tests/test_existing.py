"""Adopt an exact existing change without pretending to publish it."""
from copy import deepcopy
import unittest
from unittest.mock import patch

import test_delivery as loop
import test_stage
import test_integration as data
from ai_squad.v2.existing import ExistingChanges, validate
from ai_squad.v2.reviewer import ReviewSubmission


class Existing(unittest.TestCase):
    def setUp(self):
        f = self.f = loop.DeliveryTests()
        gates = self.gates = test_stage.Gates()
        for case in (f, gates):
            case.setUp()
            self.addCleanup(case.doCleanups)
        f.config.update(gates.f.config)
        f.tracker.items["issue"].update(revision=data.BASE, criterion="one")
        gates.git.policy["reviewers"] = {"reviewer": 4}
        gates.responses[data.REVIEWS] = []
        self.posts = []
        pin = dict(base=data.BASE, head=data.HEAD, ref="other/one", number=7, author=15,
                   principal="reviewer", criterion="one")
        gates.pr.update(html_url=data.URL.split("#")[0], user=dict(id=pin["author"]))
        gates.pr["head"]["ref"] = pin["ref"]
        self.pins = dict(issue=dict(pull=pin, author_principal="original"))
        gates.stage.adoptions = self.pins
        f.checks.existing = ExistingChanges(gates.git, self.pins)
        original = f.worker.send

        def work(job, packet):
            result = original(job, packet)
            if job["action"] == "review":
                result["evidence"] = "review-pass/" + job["id"] + "/" + job["revision"]
            return result

        def submit(method, path, token, body, **kwargs):
            self.assertEqual((method, path, token), ("POST", data.PULL + "/reviews", "fixture"))
            self.assertEqual((body["commit_id"], body["event"]), (data.HEAD, "APPROVE"))
            self.posts.append(body)
            gates.responses[data.REVIEWS].append(dict(id=10, user=dict(id=4), html_url=data.URL, commit_id=data.HEAD,
                                                     submitted_at=data.DATED, state="APPROVED", body=body["body"]))
            raise TimeoutError("simulated response loss")

        f.worker.send = work
        f.checks.publish = object()
        f.checks.attest = ReviewSubmission(gates.git, f.config, dict(key="", identity={}, principal="reviewer",
                                          author=8), lambda job: job in f.ledger.pending(),
                                          credential=lambda *_: "fixture", request=submit, adoptions=self.pins)
        f.checks.stage = gates.stage
        f.checks.integration = gates.git.integration

    def test_changed_app_reservation_blocks_merge(self):
        self.gates.pr["mergeable"] = False
        for _ in range(10):
            self.f.scan()
        job = next(j for j, r in self.f.ledger.rows() if j["action"] == "attest" and r)
        approval = self.gates.responses[data.REVIEWS][0]
        approval["body"] = "Technical PASS " + data.HEAD + "\nReservation " + "0" * 64
        with self.assertRaises(ValueError):
            self.f.checks.attest.readback(job)
        self.gates.pr["mergeable"] = True
        for _ in range(10):
            self.f.scan()
        self.assertFalse(self.gates.writes)

    def test_reuses_once_and_recovers_approval_then_verifies_frozen_revision(self):
        f = self.f
        for _ in range(22):
            f.scan()
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(self.gates.writes), 1)
        self.assertEqual([(j["action"], j["revision"]) for j in f.worker.calls
                          if j["action"] not in ("provision", "retire")],
                         [("review", data.HEAD), ("test", data.FROZEN)])
        self.assertEqual(f.tracker.items["issue"]["projection"]["state"], "acceptance")
        self.assertTrue(all(j["action"] != "publish" for j, _ in f.ledger.rows()))
        job = next(j for j, _ in f.ledger.rows() if j["action"] == "attest")
        self.assertIsNone(job["packet"]["published"])
        self.assertIn("original", job["packet"]["review"]["packet"]["exclude"])
        self.assertFalse(f.worker.bindings)

    def test_stale_ref_has_no_fallback_to_implementation(self):
        self.gates.pr["head"]["ref"] = "other/changed"
        for _ in range(3):
            self.f.scan()
        self.assertFalse(self.f.worker.calls or self.posts or self.gates.writes)

    def test_retirement_after_rejected_review_then_new_repair(self):
        self.f.worker.review_fails = True
        for _ in range(9):
            self.f.scan()
            if any(j["action"] == "repair" for j in self.f.worker.calls):
                break
        repairs = [j for j in self.f.worker.calls if j["action"] == "repair"]
        self.assertEqual([j["revision"] for j in repairs], [data.BASE])
        self.assertIn(data.HEAD, repairs[0]["packet"]["exclude_revisions"])
        self.assertIn("reviewer", repairs[0]["packet"]["exclude"])
        self.assertFalse(self.posts or self.gates.writes)

    def test_conflicting_pins_fail_closed(self):
        binding = dict(adoptions=self.pins, review_app=dict(principal="reviewer"),
                       publication=dict(author=8, routes={"issue":dict(base=data.BASE, criterion="one",
                                                                    principal="builder")}),
                       github=self.gates.git.policy, stage=self.gates.policy,
                       worker=dict(profiles=[dict(principal="reviewer", capabilities=["review"])]))
        validate(binding)
        for change in (dict(author=8), dict(author=4), dict(base=data.FROZEN), dict(criterion="two")):
            with patch.dict(self.pins["issue"]["pull"], change), self.assertRaises(ValueError):
                validate(binding)
        for name in ("reviewer", " "):
            with patch.dict(self.pins["issue"], author_principal=name), self.assertRaises(ValueError):
                validate(binding)
        other = deepcopy(binding)
        other["adoptions"]["other"] = other["adoptions"]["issue"]
        other["publication"]["routes"]["other"] = other["publication"]["routes"]["issue"]
        with self.assertRaises(ValueError):
            validate(other)

    def test_changed_after_provision_retires_without_dispatching(self):
        self.f.scan()
        self.assertTrue(self.f.worker.bindings)
        self.gates.pr["head"]["sha"] = data.FROZEN
        for _ in range(3):
            self.f.scan()
        self.assertFalse(self.f.worker.bindings)
        self.assertEqual([j["action"] for j in self.f.worker.calls], ["provision", "retire"])
        self.assertFalse(self.posts or self.gates.writes)

    def test_untrusted_review_receipt_cannot_authorize_an_existing_pr(self):
        self.gates.pr["mergeable"] = False
        for _ in range(10):
            self.f.scan()
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(self.gates.writes)
        job = next(j for j, _ in self.f.ledger.rows() if j["action"] == "attest")
        for field, value in (("attempt", 1), ("exclude", ["unrelated"]), ("references", [])):
            with patch.dict(job["packet"]["review"]["packet"], {field:value}), self.assertRaises(ValueError):
                self.f.checks.attest.readback(job)
        with patch.dict(job["packet"], published={"status":"pass"}), self.assertRaises(ValueError):
            self.f.checks.attest.readback(job)

    def test_negative_review_drift_stops_derived_repair(self):
        self.f.worker.review_fails = True
        for _ in range(8):
            self.f.scan()
            if any(j["action"] == "review" for j in self.f.worker.calls):
                break
        self.gates.pr["head"]["sha"] = data.FROZEN
        for _ in range(5):
            self.f.scan()
        self.assertEqual([j["action"] for j in self.f.worker.calls], ["provision", "review", "retire"])
        self.assertEqual(self.f.tracker.items["issue"]["projection"]["state"], "held")
        self.assertFalse(self.posts or self.gates.writes or self.f.worker.bindings)

    def test_pr_closed_between_repair_provision_and_dispatch(self):
        self.f.worker.review_fails = True
        for _ in range(8):
            self.f.scan()
            if any(j["action"] == "provision" and j["packet"]["phase"] == "repair" for j in self.f.worker.calls):
                break
        self.gates.pr.update(state="closed")
        for _ in range(4):
            self.f.scan()
        self.assertEqual([j["action"] for j in self.f.worker.calls],
                         ["provision", "review", "retire", "provision", "retire"])
        self.assertFalse(self.posts or self.gates.writes or self.f.worker.bindings)

    def test_changed_origin_after_repair_never_publishes(self):
        self.f.worker.review_fails = True
        sent = []

        class Publication:
            def ready(self, job):
                return True

            def submit(self, job, current):
                sent.append(job)

        self.f.checks.publish = Publication()
        for _ in range(10):
            self.f.scan()
            if any(j["action"] == "repair" for j in self.f.worker.calls):
                break
        self.gates.pr["head"]["ref"] = "other/drift"
        for _ in range(6):
            self.f.scan()
        self.assertTrue(any(j["action"] == "repair" for j in self.f.worker.calls))
        self.assertFalse(sent or self.posts or self.gates.writes or self.f.worker.bindings)
        self.assertFalse(any(job["action"] == "publish" for job, _ in self.f.ledger.rows()))
