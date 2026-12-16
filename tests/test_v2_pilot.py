"""Offline paired last-seat measurements, V2-03/05/10."""

import json
import unittest
from unittest.mock import patch

from ai_squad.v2 import pilot


class PilotTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = pilot.run_pilot()

    def test_matched_inputs_and_measured_costs(self):
        self.assertTrue(self.report["passed"])
        self.assertEqual(self.report, json.loads(json.dumps(self.report, allow_nan=False)))
        for pair in self.report["pairs"].values():
            self.assertEqual(pair["v1"]["inputs"], pair["v2"]["inputs"])
            for arm in pair.values():
                self.assertEqual(arm["inputs"]["evidence"], [])
                self.assertTrue(arm["accepted"])
                self.assertEqual(arm["independent_check"], {"granted": 1, "remaining": 0})
                self.assertEqual(arm["sends"], len(arm["actions"]))
                self.assertLessEqual(arm["sends"], 32)
                self.assertGreater(arm["time_to_verified_acceptance_ns"], 0)
                self.assertEqual(arm["storage_growth_bytes"], arm["final_bytes"] - arm["initial_bytes"])
                self.assertGreater(arm["storage_growth_bytes"], 0)
                for metric in ("missed_defects", "billable_usage", "simulated_cost", "budget_overruns"):
                    self.assertEqual(arm[metric], 0)

    def test_failed_experiment_guides_one_repair_then_independent_review_and_retest(self):
        for arm in self.report["pairs"]["broken"].values():
            self.assertEqual(arm["source_changes"], 1)
            self.assertNotEqual(arm["candidate"], arm["inputs"]["initial_revision"])
            actions = arm["actions"][-4:]
            self.assertEqual([a["action"] for a in actions], ["check", "repair", "review", "retest"])
            self.assertEqual([a["status"] for a in actions], ["fail", "pass", "pass", "pass"])
            self.assertEqual(actions[0]["result"], {"granted": 2, "remaining": -1})
            self.assertEqual(len({a["worker"] for a in actions[1:]}), 3)
            self.assertEqual(actions[-1]["proofs"]["protected-integration"], actions[-2]["evidence"])
            self.assertEqual(actions[-1]["proofs"]["checks"], actions[-1]["evidence"])
            for action in actions[1:]:
                self.assertEqual(action["candidate"], arm["candidate"])
                self.assertIn(arm["candidate"], action["evidence"])
        for arm in self.report["pairs"]["conforming"].values():
            self.assertEqual(arm["source_changes"], 0)
            self.assertEqual(arm["candidate"], arm["inputs"]["initial_revision"])
            self.assertNotIn("repair", [a["action"] for a in arm["actions"]])

    def test_lost_reply_is_recovered_once_separately_from_required_decisions(self):
        for pair in self.report["pairs"].values():
            old, new = pair["v1"], pair["v2"]
            self.assertEqual(old["decisions"], ["prd", "scope", "accept"])
            self.assertEqual(new["decisions"], ["prd", "accept"])
            self.assertEqual(old["manual_reports"], [old["lost_response"]])
            self.assertEqual(new["manual_nudges"], 0)
            for arm in pair.values():
                self.assertEqual(arm["recovered_receipt"], arm["lost_response"])
                self.assertEqual(sum(a["id"] == arm["lost_response"] for a in arm["actions"]), 1)
            self.assertIn(new["lost_response"], new["scans"][0]["held"])
            self.assertIn(new["lost_response"], new["scans"][1]["reconciled"])
            self.assertEqual([c["status"] for c in new["cards"][-2:]], ["acceptance", "accepted"])
            self.assertEqual(new["cards"][-1]["revision"], new["candidate"])
            self.assertEqual(new["scans"][-1]["model_calls"], 0)

    def test_missing_receipt_cannot_count_as_recovery_or_acceptance(self):
        with patch.object(pilot._Trial, "readback", return_value=None):
            result = pilot._measure(pilot._v2, pilot.CORRECT)
        self.assertFalse(result["passed"])
        self.assertFalse(result["accepted"])
        self.assertEqual(result["sends"], 1)
        self.assertIsNone(result["time_to_verified_acceptance_ns"])

    def test_v1_without_a_missing_reply_needs_no_recovery(self):
        def control(trial):
            trial.inputs["lose_reply"] = None
            return pilot._baseline(trial)

        result = pilot._measure(control, pilot.CORRECT)
        self.assertTrue(result["accepted"])
        self.assertEqual(result["manual_nudges"], 0)
        self.assertFalse(result["passed"])  # control did not exercise the required fault

    def test_stale_evidence_or_unexpected_spend_invalidates_result(self):
        original = pilot.Store.evidence

        def stale(store, outcome):
            evidence = original(store, outcome)
            evidence["revision"] = "prior"
            return evidence

        with patch.object(pilot.Store, "evidence", stale):
            self.assertFalse(pilot._measure(pilot._v2, pilot.CORRECT)["passed"])

        def over_budget(trial):
            return dict(pilot._v2(trial), billable_usage=1)

        result = pilot._measure(over_budget, pilot.CORRECT)
        self.assertFalse(result["passed"])
        self.assertEqual(result["budget_overruns"], 1)
