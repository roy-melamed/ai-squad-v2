"""Run the delivery loop with an isolated forge and an independent review identity."""
import unittest
from unittest.mock import patch

import test_delivery as loop
import test_stage
import test_integration as data
from ai_squad.v2.reviewer import ReviewSubmission, identify


class App(unittest.TestCase):
    def test_identify_rejects_more_than_review_access(self):
        permissions = dict(metadata="read", pull_requests="write")
        app = dict(id=1, owner=dict(id=2), slug="checker", events=[], permissions=permissions)
        install = dict(id=4, account=dict(id=2), app_id=1, app_slug="checker", events=[], permissions=permissions,
                       repository_selection="selected", suspended_at=None)
        def get(method, path, token):
            self.assertEqual((method, token), ("GET", "fixture"))
            return app if path == "/app" else [install]

        with patch("ai_squad.v2.reviewer._sign", return_value=(1, "fixture")):
            self.assertEqual(identify("fixture", get)[0]["installation"], 4)
            for row, extra in ((app, dict(public=True)), (install, dict(repository_selection="all")),
                               (install, dict(suspended_at="today")), (permissions, dict(contents="write"))):
                with patch.dict(row, extra), self.assertRaises(ValueError):
                    identify("fixture", get)

    def test_publication_review_and_integration_replay(self):
        f, gates = loop.DeliveryTests(), test_stage.Gates()
        f.setUp()
        self.addCleanup(f.doCleanups)
        gates.setUp()
        f.config.update(gates.f.config)
        f.tracker.items["issue"].update(revision=data.BASE, criterion="one")
        gates.git.policy["reviewers"] = {"reviewer": 4}
        gates.responses[data.REVIEWS] = []
        writes, published = [], {}
        original = f.worker.send
        def work(job, packet):
            result = original(job, packet)
            if job["action"] == "repair":
                result["candidate"] = data.HEAD
            if job["action"] == "review":
                result["evidence"] = "review-pass/" + job["id"] + "/" + job["revision"]
            return result

        class Publication:
            def ready(self, job):
                return True

            def submit(self, job, current):
                if current() and job in f.ledger.pending():
                    writes.append("publication")
                    published[job["id"]] = loop.receipt(job, native_id="7", evidence=data.URL.split("#")[0])
                raise TimeoutError()

            def readback(self, job):
                return published[job["id"]]

        def submit(method, path, token, body, **kwargs):
            self.assertEqual((method, path, token), ("POST", data.PULL + "/reviews", "fixture"))
            self.assertEqual((body["commit_id"], body["event"]), (data.HEAD, "APPROVE"))
            writes.append("review")
            gates.responses[data.REVIEWS].append(dict(id=10, user=dict(id=4), html_url=data.URL, commit_id=data.HEAD,
                                                     submitted_at=data.DATED, state="APPROVED", body=body["body"]))
            raise TimeoutError()

        f.worker.send = work
        f.checks.publish = Publication()
        f.checks.attest = ReviewSubmission(gates.git, f.config, dict(key="", identity={}, principal="reviewer",
                                                                    author=8), lambda job: job in f.ledger.pending(),
                                           credential=lambda *_: "fixture", request=submit)
        f.checks.stage = gates.stage
        f.checks.integration = gates.git.integration
        for _ in range(24):
            f.scan()
        self.assertEqual(writes, ["publication", "review"])
        self.assertEqual(len(gates.writes), 1)
        self.assertEqual([job["revision"] for job in f.worker.calls if job["action"] == "test"], [data.FROZEN])
        self.assertEqual(f.tracker.items["issue"]["projection"]["state"], "acceptance")
        self.assertEqual({j["action"] for j in f.ledger.pending()}, {"freeze", "input"})
        # Forged or unrelated local results cannot supply an approval.
        job = next(job for job, _ in f.ledger.rows() if job["action"] == "attest")
        gates.pr.update(merged=False, state="open")
        for change in ({"status": "refused"}, {"revision": data.BASE}, {"evidence": "great"}):
            with patch.dict(job["packet"]["review"], change), self.assertRaises(ValueError):
                f.checks.attest.ready(job)
        self.assertEqual(writes, ["publication", "review"])
