from pathlib import Path
import tempfile
import unittest

from ai_squad.v2.learning import Archive, evaluate, fingerprint


class LearningTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.archive = Archive(Path(folder.name) / "fixture.sqlite")

    def test_reference_added_after_preview_and_recovery(self):
        draft = self.archive.put("scratch", "draft")
        untracked = self.archive.put("work", "uncommitted")
        self.assertEqual(self.archive.preview(), [draft])
        self.archive.put("hold", "preserve draft", [draft])
        for key in (draft, untracked):
            with self.assertRaises(ValueError):
                self.archive.evict([key])
        removable = self.archive.put("scratch", "unreferenced")
        self.archive.evict(self.archive.preview())
        self.assertEqual(self.archive.preview(), [])
        self.assertEqual(self.archive.get(removable), "unreferenced")
        self.assertEqual(self.archive.get(draft), "draft")

    def test_policy_needs_two_distinct_suites_owner_and_rollback(self):
        a = dict(snapshot={}, proposals=[], capacity=dict(slots=1, budget=0, max_actions=1),
                 expected={"selected": [], "deferred": [], "held": []})
        b = dict(a, proposals=[{}], expected=dict(a["expected"], held=[
            {"id": "", "reason": "invalid proposal identity"}]))
        with self.assertRaises(ValueError):
            evaluate({}, [a], [a])
        previous = None
        for policy in ({"version": "A"}, {"version": "B"}, {"version": "A"}):
            result = evaluate(policy, [a], [b])
            self.assertTrue(result["passed"])
            approval = dict(action="approve-policy", author="owner", verified=True,
                            version=fingerprint(policy), previous=previous, evaluation=fingerprint(result))
            with self.assertRaises(ValueError):
                self.archive.adopt(fingerprint(policy), result, approval, "different")
            self.archive.adopt(fingerprint(policy), result, approval, "owner")
            previous = fingerprint(policy)
            self.assertEqual(previous, self.archive.current())
