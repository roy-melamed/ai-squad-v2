"""Verify the matched benchmark and required isolated toolkit gates."""

from pathlib import Path
import json
import sys
import unittest

from ai_squad.v2.pilot import run_pilot


REQUIRED = {
    "epic_delivery": "test_supervisor_review_test_epic_then_repeat_scan",
    "interview": "test_complete_conversation_is_enough",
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


DELIVERY_REQUIRED = {
    "coverage_investigation": "test_epics.EpicTests.test_scheduled_partial_coverage_runs_disposable_inspector_once",
    "conversation": "test_conversation.Chat.test_socket_queue_dedup_bound_to_route_and_scope",
    "acceptance_coverage":
        "test_acceptance_coverage.Coverage.test_partial_pass_does_not_ask_owner_or_repeat_work",
    "unchanged_acceptance": "test_delivery_service.Supervisor.test_unchanged_assessment_reaches_acceptance",
    "withdrawn_permission": "test_delivery_service.Supervisor.test_revoked_at_send",
    "recovery_ci": "test_delivery_service.Supervisor.test_split_acceptance_revalidates_ci",
    "lease_recovery": "test_delivery.DeliveryTests.test_lost_proof_retires_unused_lease",
    "approval_binding": "test_existing.Existing.test_changed_app_reservation_blocks_merge",
    "existing_pr_review": "test_existing.Existing.test_reuses_once_and_recovers_approval_then_verifies_frozen_revision",
    "existing_pr_drift": "test_existing.Existing.test_changed_after_provision_retires_without_dispatching",
    "existing_pr_rejected": "test_existing.Existing.test_negative_review_drift_stops_derived_repair",
    "restricted_reader": "test_reader.ReaderTests.test_real_stage_read_path_uses_broker_for_graphql_and_rest",
    "stage_destination": "test_stage.Gates.test_retarget_and_changed_destination_guard_block_merge",
    "second_repair": "test_delivery_service.Supervisor.test_rejected_publication_repairs_again_from_pinned_base_and_retests_once",
    "stage_protection": "test_stage.Gates.test_stage_moved_during_final_authorization",
    "successor": "test_delivery_service.Supervisor.test_successor_runs_normal_full_outcome_after_retired_diagnostic",
    "stage_merge_recovery": "test_stage.Restart.test_merge_response_lost_readback_only_then_single_retest",
    "independent_review_app": "test_review_app.App.test_publication_review_and_integration_replay",
    "publish": "test_publication.PublicationTests.test_exact_new_branch_pr_and_readback",
    "frozen_checkout": "test_command_worker.CommandWorker.test_verified_stage_fetch_only_for_bound_frozen_commit",
    "queued_status": "test_delivery_jira.DeliveryJiraTests.test_queued_phases_move_before_acknowledged_test_and_reconcile_once",
    "delivery_full_loop":
        "test_delivery_service.Supervisor.test_delivery_supervisor_restart_full_loop_and_protected_acceptance",
    "delivery_read_only_shadow":
        "test_delivery_service.Supervisor.test_read_only_shadow_and_changed_watermark",
    "delivery_revocation":
        "test_delivery_service.Supervisor.test_revocation_after_reservation_never_launches_or_retries",
    "delivery_history_holds":
        "test_delivery_service.Supervisor.test_hold_survives_unenrollment_and_reenrollment",
    "delivery_stalled_investigation":
        "test_delivery.DeliveryTests.test_stalled_ack_is_one_investigation_and_overdue_does_not_write",
    "delivery_consumed_reply":
        "test_delivery.DeliveryTests.test_consumed_reply_is_checked_again_for_edits_removal_and_conflict",
    "delivery_bound_manifest":
        "test_delivery.DeliveryTests.test_manifest_bound_during_provision_and_actual_test",
    "integration_frozen_revision":
        "test_integration.Integration.test_exact_protected_merge_freezes_distinct_test_revision",
    "integration_independent_review":
        "test_integration.Integration.test_crossed_or_stale_review_receipts_fail_before_network",
    "integration_merge_checks":
        "test_integration.Integration.test_pr_only_checks_do_not_attest_to_the_stage_merge",
    "integration_effective_protection":
        "test_integration.Integration.test_rulesets_require_all_equivalent_controls_after_classic_404",
    "worker_restart_no_replay":
        "test_ephemeral.Leases.test_restart_after_ack_does_not_restart_or_resend",
    "worker_stalled_ack":
        "test_ephemeral.Leases.test_stalled_worker_ack_does_not_establish_completion",
    "worker_source_scope":
        "test_command_worker.CommandWorker.test_source_scope_and_returned_checkout_must_be_exact",
    "worker_source_candidate":
        "test_command_worker.CommandWorker.test_source_repair_creates_one_clean_child_and_keeps_both_originals",
    "worker_failed_repair":
        "test_command_worker.CommandWorker.test_failure_retains_partial_edit_and_retires",
    "worker_refused_repair":
        "test_command_worker.CommandWorker.test_refusal_retains_partial_edit_and_retires",
    "worker_uncertain_repair":
        "test_command_worker.CommandWorker.test_uncertain_repair_never_packages",
    "worker_exact_checkout":
        "test_command_worker.CommandWorker.test_offline_repair_supplies_a_separate_read_only_checkout_for_review",
    "worker_native_identity":
        "test_command_worker.CommandWorker.test_recycled_native_session_cannot_acknowledge",
    "worker_submitted_review":
        "test_command_worker.CommandWorker.test_review_cannot_pass_with_free_text_as_evidence",
    "tracker_lost_write":
        "test_delivery_jira.DeliveryJiraTests.test_atomic_change_lost_response_and_restart_readback",
    "tracker_bound_reply":
        "test_delivery_jira.DeliveryJiraTests.test_only_exact_plain_unedited_human_reply_after_bound_prompt",
    "tracker_human_transition":
        "test_delivery_jira.DeliveryJiraTests.test_accept_only_exact_candidate_and_no_human_transition",
    "tracker_partial_oauth_write":
        "test_delivery_jira.DeliveryJiraTests.test_oauth_interrupted_after_transition_stays_pending",
    "tracker_incomplete_history":
        "test_delivery_jira.DeliveryJiraTests.test_unconfirmed_dependencies_and_incomplete_history_never_advance",
}

class Evidence(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.successes = set()

    def addSuccess(self, test):
        self.successes.add(test.id())
        super().addSuccess(test)


def gate_results(successes):
    gates = {
        name: sorted(case for case in successes if case.endswith("." + method))
        for name, method in REQUIRED.items()
    }
    gates.update({
        name: [case] if case in successes else [] for name, case in DELIVERY_REQUIRED.items()
    })
    return gates


def verify():
    suite = unittest.defaultTestLoader.discover(str(Path(__file__).resolve().parent / "tests"))
    result = unittest.TextTestRunner(resultclass=Evidence).run(suite)
    gates = gate_results(result.successes)
    benchmark = run_pilot()
    passed = (result.wasSuccessful() and not result.skipped
              and all(len(checks) == 1 for checks in gates.values()) and benchmark["passed"])
    return {"passed": bool(passed), "scope": "isolated pilot", "gates": gates,
            "tests": result.testsRun, "booking_benchmark": benchmark}


if __name__ == "__main__":
    evidence = verify()
    print(json.dumps(evidence, indent=2, sort_keys=True))
    sys.exit(0 if evidence["passed"] else 1)
