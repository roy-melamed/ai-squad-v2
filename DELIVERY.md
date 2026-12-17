# Outcome delivery engine

Use `ai_squad.v2.delivery.scan_once(config, ledger, tracker, worker, checks,
clock)` for one bounded project scan. Give each project a dedicated private
`DeliveryLedger(root, project)`. Reopen a provisioned journal with
`existing=True`. The caller owns service scheduling, real adapter bindings,
independent review of the rollout candidate, and per-project activation under
one writer. See [the handover procedure](HANDOVER.md) for activation and rollback.

`tracker.read()` supplies a complete project snapshot with an immutable input
revision, authorized outcome, frozen criterion, dependencies, holds, source
token, verified replies and observed projection. `checks.authorize` verifies
the current approval and writer grant against that snapshot. The engine
rechecks the observation and authorization immediately before admitting each
effect. The tracker adapter must conditionally apply the projection using the
expected input revision and source token. The worker adapter must verify the
native session and lease at the operation boundary.

A scan first reads back its outstanding reservations. It selects an available
verified worker by capability and stable identity order or reserves an
on-demand provision request. A provision receipt binds a project, repository,
worker, principal, native session and lease. Each lease receives one work
operation. The engine reserves retirement after verified settlement. An
uncertain start, send, retirement or tracker write can only be reconciled
through the native adapter's `readback(job)`. Preserve the same journal across
restart and rollback. Terminal refusals stay in the journal and hold the
affected outcome.

An assessment pass leaves source unchanged and opens candidate-specific
human acceptance. A failed assessment can lead to bounded repair, exact review,
current CI and verified protected integration, and an independent test of
the frozen integration revision. Acceptance names the tested integration revision. Verification uses distinct principals. Exhausted
correction opens an investigation with an owner and deadline. A changed input
requires fresh work and evidence. Rejected evidence holds the candidate.
Coordinator and human roles are supplied by configuration. The engine grants
no deployment, extra spending or final acceptance authority.

Tracker projection publishes a worker as active after a matching acknowledgment.
The projection records the last verified result, the candidate, the next action
and the next check time. Where a decision is open, it identifies the human
decision owner. Native tracker readback must echo the full intent. Failed or
ambiguous projection stops further effects for the affected outcome until
reconciled. Source and revision checks belong in the adapter as well as the
scan. Adapters must bound their calls and retain original operation bindings
and evidence.

The engine supports one frozen criterion per outcome and grant. Each scan
admits at most one lifecycle action per outcome, along with projection and
receipt reconciliation. The capacity limit is per project. Cross-project
fairness, permission discovery, worker isolation, protected integration and
native evidence authentication are responsibilities of the supervisor and
adapters. Repository tests use injected fixture adapters. Live activation and
rollback evidence are separate handover checks.

## Liveness, retained holds and decision history

When the worker adapter reports an acknowledged reservation stalled, project
one coordinator-owned investigation with a recorded deadline and recheck time.
Keep the original reservation pending for readback. A late verified terminal
receipt can settle it and permit retirement. The scan report lists observed
projection deadlines that have passed under `overdue`. These observations add
no tracker comments and preserve the original recheck time.

Refusals survive input changes. An explicit hold still in effect when the input
revision changes stays held for reconciliation. Exhausted correction stays
held across input changes under the same grant. A repeat scan checks the
original worker and retirement receipts through the ledger and native readback.

Tracker snapshots must include the current native evidence for decisions
already consumed on the current input, including after later projections.
A missing, edited, stale or conflicting reply holds further progress. A
tracker adapter that exposes replies only after the latest projection must
supply complete verified reply history before enabling this workflow live.

Set `require_manifest=True` with an integration adapter that returns a complete
manifest and its digest. The adapter receives the original full independent
review receipt. Both provision and test carry the entire verified proof,
including the frozen revision and manifest when supplied. The engine verifies
proof immediately before both effects and checks it again before accepting a
test result for human review. Changed proof holds the reserved scope for
reconciliation.

### A failed review with missing evidence

When a published change exhausts its repair allowance, preserve the failed
review and investigate the finding. If the missing evidence is now available,
a separately authorized binding can pin one supplemental review for that
outcome in engine.review_supplements. The default is disabled. The value is
the digest of the exact failed receipt, publication identity, candidate,
baseline, reviewer, pull request and successful required checks from the
stage adapter. Inspect the finding and the evidence before enrollment.
Include the finding and check results in the independent reviewer's input.

Provision a fresh session once on the unchanged head. Verify the pinned
checks before provisioning, delivery, approval and integration. The extra
review cannot extend the repair budget, substitute for an independent
verdict, replay an uncertain delivery or resume a refusal. Another failure
returns to investigation. Keep the original verdict and all receipts.

### Retest after a test environment failure

Investigate the failed test, preserve its result and retire its lease. Reproduce
the failure in the service environment and independently verify the correction.
Only side-effect-free testing is eligible. An operator may then authorize a
new binding with one entry in `engine.frozen_retests` for that outcome. Its
value is the SHA-256 of the canonical JSON array of the original test job and
its failed receipt. The default is disabled. Recheck all original integration
evidence, dependencies, approvals and the current protected candidate before
provisioning and delivery.

Use a fresh session. The tester may retain its identity and must remain
independent of the authors and reviewers. A failed retest returns to
investigation. Preserve the pin through acceptance and readback. Never use
this path for a refusal, uncertain effect, new publication, paid call,
persistent test data or a second attempt at a one-time external effect.
