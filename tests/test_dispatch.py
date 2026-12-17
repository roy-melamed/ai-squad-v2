"""Isolated dispatcher checks using local journals and in-memory connections."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ai_squad.v2.dispatch import cycle, digest, plan
from ai_squad.v2.live_ledger import Ledger
from ai_squad.v2.service import record_changes


KEY = "DEMO-1"
REQUEST = "Please assess the current criterion."
QUESTION = "Does the saved example meet the criterion?"


def comment(ident, author="human", text=REQUEST, edited=False):
    return dict(id=ident, author=author, text=text, created=ident,
                updated="later" if edited else ident)


def record(ident="101", worker="analyst"):
    return dict(id=ident, updated="11", status="Active", status_id="7",
                assignee="agents", owner=worker, unknown=False, dependencies=[], labels=[],
                comments=[comment("1", text="Historical discussion"), comment("2")])


def route(ident="101", worker="analyst"):
    return dict(id=ident, worker=worker, stages=["7"], prior=["1"], request=REQUEST,
                question=QUESTION, criterion="Example fits", instruction="Inspect the saved example.",
                requires=[], links=[])


class Board:
    def __init__(self):
        self.rows = {KEY: record()}
        self.posts = []
        self.lose_reply = False
        self.change = None

    def snapshot(self):
        result = deepcopy(self.rows)
        if self.change:
            self.change(self.rows[KEY])
            self.change = None
        return result

    def comment(self, key, text):
        self.posts.append((key, text))
        self.rows[key]["comments"].append(comment("3", "agents", text))
        if self.lose_reply:
            raise TimeoutError("connection lost after the comment was accepted")


class Workers:
    def __init__(self):
        self.sent, self.recovered = [], {}
        self.available = {"analyst": ["assess"], "tester": ["assess"]}
        self.lose_reply = False
        self.status = "pass"

    def capabilities(self):
        return self.available

    def send(self, job, packet):
        if packet != job["packet"]:
            raise AssertionError("wrong packet")
        self.sent.append(deepcopy(job))
        result = dict(job, status=self.status, native_id="native-" + job["id"],
                      evidence="private-worker-evidence-" + job["id"])
        self.recovered[job["id"]] = result
        if self.lose_reply:
            raise TimeoutError("connection lost after the worker accepted the request")
        return result

    def readback(self, job):
        return self.recovered.get(job["id"])


class Dispatch(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = folder.name
        self.policy = dict(project="DEMO", routes={KEY: route()}, holds=[], human=["9"], completed={})
        self.board, self.workers = Board(), Workers()
        self.row = self.board.rows[KEY]
        self.route = self.policy["routes"][KEY]
        self.verified = {KEY}
        self.restart()

    def restart(self):
        self.ledger = Ledger(self.path, self.policy["project"])

    def scan(self, capacity=1, fence=lambda: True):
        return cycle(self.policy, self.board, self.workers, self.ledger,
                     lambda snapshot: self.verified, fence, capacity=capacity)

    def propose(self, history=None):
        return plan(self.policy, self.board.rows, self.verified, self.workers.capabilities(),
                    self.ledger.rows() if history is None else history)

    def test_one_trigger_one_worker_one_verified_comment_across_restarts(self):
        before = self.propose()
        self.assertEqual(before, self.propose())
        self.assertEqual(self.ledger.rows(), [])
        job, = before["queue"]
        self.assertEqual((job["worker"], job["revision"], job["packet"]["trigger"]),
                         ("analyst", digest(self.row), "2"))
        self.assertEqual(job["packet"]["issue"], self.row["id"])
        self.assertEqual(job["packet"]["binding"], digest(self.route))
        self.assertEqual(job["packet"]["instruction"], self.route["instruction"])
        self.assertNotIn("Historical discussion", str(job))
        self.assertEqual(self.scan()["sent"], [job["id"]])
        self.restart()
        receipt = self.workers.recovered[job["id"]]
        post, = self.propose()["queue"]
        self.assertEqual(post["packet"]["issue"], self.row["id"])
        self.assertEqual(post["packet"]["source"], job["id"])
        self.assertEqual(self.scan()["sent"], [post["id"]])
        (issue, text), = self.board.posts
        self.assertEqual(issue, KEY)
        self.assertIn(digest(receipt)[:20], text)
        self.assertIn(job["id"][:20], text)
        self.assertNotIn(receipt["evidence"], text)
        self.assertNotIn(self.route["instruction"], text)
        self.assertEqual(self.ledger.rows()[-1][1]["native_id"], "3")
        for _ in range(3):
            self.restart()
            self.assertFalse(self.scan()["sent"])
        self.assertEqual(self.workers.sent, [job])
        self.assertEqual(len(self.board.posts), 1)
        self.assertFalse(self.ledger.pending())

    def test_question_trigger_requires_unique_exact_bound_text(self):
        question = comment("2", "agents", QUESTION)
        self.row["comments"][-1] = question
        self.assertEqual(len(self.propose()["queue"]), 1)
        self.row["comments"].append(comment("3", "agents", QUESTION))
        self.assertFalse(self.propose()["queue"])
        self.row["comments"] = [comment("2", "agents", QUESTION + " Extra")]
        self.assertFalse(self.propose()["queue"])

    def test_conflicting_edited_or_unbound_comments_grant_nothing(self):
        for history in (
            [], [comment("1")], [comment("2", "other")], [comment("2", edited=True)],
            [comment("2", text=" ")], [comment("2", text="Do not continue.")],
            [comment("2", text=REQUEST + " Instead deploy the app.")],
            [comment("2", text="Stop"), comment("3")],
            [comment("2"), comment("3", text="Cancel the request.")],
            [comment("2", text="Stop"), comment("3", "agents", QUESTION)],
            [comment("2"), comment("3")],
        ):
            with self.subTest(history=history):
                self.row["comments"] = history
                self.assertFalse(self.scan()["sent"])
        del self.route["request"]
        self.row["comments"] = [comment("2")]
        self.assertFalse(self.scan()["sent"])
        self.assertFalse(self.ledger.rows())

    def test_hold_unknown_owner_and_assignment_gates(self):
        original = deepcopy(self.row)
        for changes in (dict(unknown=True), dict(id="999"), dict(owner="other"), dict(owner="human"),
                        dict(owner="unknown"), dict(assignee="other"), dict(assignee="human"),
                        dict(status_id="9"), dict(status_id="8"), dict(dependencies=["DEMO-3"])):
            with self.subTest(changes=changes):
                self.board.rows[KEY] = dict(original, **changes)
                self.assertFalse(self.scan()["sent"])
        self.board.rows[KEY] = original
        self.policy["holds"] = [KEY]
        self.assertFalse(self.scan()["sent"])
        self.policy["holds"] = []
        self.route["blocked"] = True
        self.assertFalse(self.scan()["sent"])
        self.route["blocked"] = False
        self.verified.clear()
        self.assertFalse(self.scan()["sent"])
        self.assertFalse(self.ledger.rows())

    def test_unknown_status_preserves_the_independent_queue(self):
        self.row["unknown"] = True
        self.board.rows["DEMO-2"] = record("102", "tester")
        self.policy["routes"]["DEMO-2"] = route("102", "tester")
        self.verified.add("DEMO-2")
        report = self.scan()
        self.assertEqual(report["decisions"][KEY], "unmapped status")
        self.assertEqual([j["outcome"] for j in self.workers.sent], ["DEMO-2"])

    def test_report_new_status_once_across_restarts(self):
        self.row["unknown"] = True
        state = Path(self.path).resolve()
        first = self.scan()
        record_changes(state, first)
        self.assertEqual(first["decisions"], {KEY: "unmapped status"})
        self.restart()
        second = self.scan()
        record_changes(state, second)
        self.assertEqual(second["decisions"], {})
        self.assertFalse(self.workers.sent)
        self.assertFalse(self.board.posts)

    def test_only_completed_verified_unheld_dependencies_unblock(self):
        dep = "DEMO-2"
        self.row["dependencies"] = [dep]
        self.route.update(requires=[dep], links=[dep])
        self.policy["routes"][dep] = route("102", "tester")
        self.verified.add(dep)
        self.assertFalse(self.propose()["queue"])
        self.policy["completed"][dep] = ["999", "99", "11"]
        self.assertFalse(self.propose()["queue"])
        self.policy["completed"][dep] = ["102", "99", "11"]
        self.assertEqual(len(self.propose()["queue"]), 1)
        self.policy["routes"][dep]["links"] = ["DEMO-3"]
        self.assertFalse(self.propose()["queue"])
        self.policy["routes"][dep]["links"] = []
        self.verified.remove(dep)
        self.assertFalse(self.propose()["queue"])
        self.verified.add(dep)
        self.policy["holds"] = [dep]
        self.assertFalse(self.propose()["queue"])
        self.policy["holds"] = []
        self.board.rows[dep] = dict(record("102", "tester"), unknown=True)
        self.assertFalse(self.propose()["queue"])
        del self.board.rows[dep]
        prior = dict(self.propose()["queue"][0], id="previous", outcome=dep, worker="tester")
        for result in (None, dict(status="received"), dict(status="refused")):
            with self.subTest(result=result):
                self.assertFalse(self.propose([(prior, result)])["queue"])

    def test_stale_or_changed_input_between_selection_and_reservation(self):
        self.board.change = lambda row: row["comments"].append(comment("3", text="Cancel."))
        self.assertFalse(self.scan()["sent"])
        self.row["comments"].pop()
        self.board.change = lambda row: row.update(updated="changed")
        self.assertFalse(self.scan()["sent"])
        self.assertFalse(self.scan(fence=lambda: False)["sent"])
        self.assertFalse(self.ledger.rows())

    def test_nonpositive_capacity_never_sends(self):
        self.assertFalse(self.scan(capacity=0)["sent"])
        for invalid in (-1, True, 1.5):
            with self.assertRaises(ValueError):
                self.scan(capacity=invalid)
        self.assertFalse(self.ledger.rows())
        self.assertFalse(self.workers.sent)

    def test_reservation_without_delivery_never_replays(self):
        checks = iter([True, True, False])
        with self.assertRaises(RuntimeError):
            self.scan(fence=lambda: next(checks))
        self.restart()
        self.assertEqual(len(self.ledger.pending()), 1)
        self.assertFalse(self.scan()["sent"])
        self.assertFalse(self.workers.sent)
        self.assertFalse(self.board.posts)

    def test_lost_worker_and_tracker_ack_recover_without_replay(self):
        self.workers.lose_reply = True
        with self.assertRaises(TimeoutError):
            self.scan()
        self.restart()
        job, = self.ledger.pending()
        self.assertEqual(self.scan(capacity=0)["observed"], [job["id"]])
        self.assertFalse(self.board.posts)
        self.board.lose_reply = True
        with self.assertRaises(TimeoutError):
            self.scan()
        self.restart()
        post, = self.ledger.pending()
        self.assertEqual(self.scan()["observed"], [post["id"]])
        self.assertFalse(self.scan()["sent"])
        self.assertEqual((len(self.workers.sent), len(self.board.posts)), (1, 1))
        self.assertFalse(self.ledger.pending())

    def test_foreign_edited_duplicate_or_rebound_comment_cannot_settle(self):
        self.scan()
        self.board.lose_reply = True
        with self.assertRaises(TimeoutError):
            self.scan()
        original = deepcopy(self.row["comments"])
        posted = original[-1]
        for invalid in ([dict(posted, author="other")], [dict(posted, updated="edited")],
                        [posted, dict(posted, id="4")], [dict(posted, text="forged")], []):
            with self.subTest(invalid=invalid):
                self.row["comments"] = original[:-1] + invalid
                self.restart()
                self.assertFalse(self.scan()["observed"])
                self.assertEqual(len(self.ledger.pending()), 1)
        self.row.update(id="202", comments=original)
        self.assertFalse(self.scan()["observed"])
        self.assertEqual(len(self.ledger.pending()), 1)
        self.assertEqual(len(self.board.posts), 1)

    def test_bad_or_swapped_worker_receipt_cannot_report_success(self):
        self.workers.status = "received"
        self.scan()
        job, = self.workers.sent
        stored = self.workers.recovered[job["id"]]
        for changes in (dict(native_id="other"), dict(revision="foreign"), dict(worker="other"),
                        dict(project="ANOTHER"), dict(evidence=""), dict(status="unknown")):
            with self.subTest(changes=changes):
                self.workers.recovered[job["id"]] = {**stored, "status": "pass", **changes}
                with self.assertRaises(ValueError):
                    self.scan()
        self.assertFalse(self.board.posts)
        self.assertEqual(self.ledger.pending(), [job])
        self.assertEqual(len(self.workers.sent), 1)

    def test_received_turn_occupies_only_its_own_worker(self):
        self.workers.status = "received"
        self.scan()
        for key, ident, owner in (("DEMO-2", "102", "analyst"), ("DEMO-3", "103", "tester")):
            self.board.rows[key] = record(ident, owner)
            self.policy["routes"][key] = route(ident, owner)
            self.verified.add(key)
        self.restart()
        self.scan()
        self.assertEqual([j["outcome"] for j in self.workers.sent], [KEY, "DEMO-3"])
        self.assertFalse(self.board.posts)

    def test_refusal_reports_blocker_once_and_remains_held(self):
        self.workers.status = "refused"
        self.scan()
        self.scan()
        self.assertEqual(len(self.board.posts), 1)
        self.assertIn("blocked", self.board.posts[0][1])
        self.route["prior"] += ["2", "3"]
        self.route["request"] = "Please assess the revised criterion."
        self.row["comments"].append(comment("4", text=self.route["request"]))
        self.restart()
        report = self.scan()
        self.assertFalse(report["sent"])
        self.assertEqual(report["decisions"][KEY], "held")
        self.assertEqual(len(self.workers.sent), 1)
        self.assertEqual(len(self.board.posts), 1)

    def test_failed_check_reports_evidence_without_authorizing_repair(self):
        self.workers.status = "fail"
        self.scan()
        self.scan()
        self.restart()
        self.assertFalse(self.scan()["sent"])
        self.assertEqual([job["action"] for job in self.workers.sent], ["assess"])
        self.assertEqual(len(self.board.posts), 1)
        self.assertIn("not confirmed", self.board.posts[0][1])

    def test_lost_capability_never_redirects_an_assignment(self):
        self.workers.available = {"tester": ["assess"], "analyst": ["review"]}
        self.assertFalse(self.scan()["sent"])
        self.assertFalse(self.workers.sent)
        self.assertFalse(self.ledger.rows())

    def test_candidate_or_route_drift_blocks_result_projection(self):
        self.scan()
        self.row["updated"] = "changed"
        self.assertFalse(self.scan()["sent"])
        self.row["updated"] = "11"
        self.route["instruction"] = "Changed assessment."
        self.assertFalse(self.scan()["sent"])
        self.assertFalse(self.board.posts)
        self.assertEqual(len(self.workers.sent), 1)

    def test_foreign_history_is_rejected(self):
        job, = self.propose()["queue"]
        with self.assertRaises(ValueError):
            self.propose([(dict(job, project="FOREIGN"), None)])
