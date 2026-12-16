"""Produce a single verdict for the matched benchmark AND isolated pilot gates."""

from pathlib import Path
import json
import sys
import unittest

from ai_squad.v2.pilot import run_pilot


REQUIRED = {
    "paired_observation": "test_previously_delivered_action_never_replays",
    "live_recovery": "test_lost_worker_and_tracker_ack_recover_without_replay",
    "live_fence": "test_rollback_cannot_overlap_and_keeps_receipts",
    "live_isolation": "test_scan_drains_all_projects_on_outage_and_full_capacity",
    "handover_checkpoint": "test_only_scan_nonce_is_ignored",
    "restart_and_outage": "test_process_exit_after_worker_commit_and_independent_alert",
    "stall": "test_stalled_ack_moves_to_readback_and_late_result_advances_once",
    "coordinator": "test_coordinator_refusal_does_not_starve_independent_project",
    "adapter_matrix": "test_independent_swaps_share_instructions_and_isolate_project",
    "board": "test_board_verified_twice_and_concurrent_card_delivery",
    "owner_reply": "test_scans_require_receipt_and_verified_decision_on_tested_candidate",
    "replay": "test_persistent_correction_evidence_and_reply",
    "rollback": "test_rollback_stops_fixture_dispatch_and_preserves_receipts",
    "approval": "test_bound_approval_only",
    "retention": "test_reference_added_after_preview_and_recovery",
}


class Evidence(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.successes = set()

    def addSuccess(self, test):
        self.successes.add(test.id())
        super().addSuccess(test)


def verify():
    suite = unittest.defaultTestLoader.discover(str(Path(__file__).resolve().parent / "tests"))
    result = unittest.TextTestRunner(resultclass=Evidence).run(suite)
    gates = {name: [case for case in sorted(result.successes) if case.endswith("." + method)]
             for name, method in REQUIRED.items()}
    benchmark = run_pilot()
    passed = (result.wasSuccessful() and not result.skipped
              and all(len(checks) == 1 for checks in gates.values()) and benchmark["passed"])
    return {"passed": bool(passed), "scope": "isolated pilot", "gates": gates,
            "tests": result.testsRun, "booking_benchmark": benchmark}


if __name__ == "__main__":
    evidence = verify()
    print(json.dumps(evidence, indent=2, sort_keys=True))
    sys.exit(0 if evidence["passed"] else 1)
