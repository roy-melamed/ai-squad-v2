# Moving a project to a shared dispatcher

One long-running process visits the projects in a private registry. It reconciles outstanding work, then selects a new check based on an approved criterion, unsatisfied evidence, the responsible capability and capacity. It uses no standing chain of agent roles. A project with a failed connection yields to the next one. A different transport can implement the same snapshot, capability, send and receipt contracts. The pilot and its frozen comparison code can be left out of a live installation.

## Opt-in delivery supervisor

Use [delivery-service.md](delivery-service.md) for the delivery registry,
shadow command, journal initialization, activation grant and service commands.
The [delivery engine](DELIVERY.md) routes by capability and binds each
disposable worker to one reservation, project and exact revision. Require
independent principals for implementation, review and frozen-candidate
testing across harnesses. The [command worker](command-worker.md) is a Linux
option with pinned executables and externally enforced sandbox and credential
isolation.

Delivery can assess, route bounded repair and review, verify current CI and
protected integration evidence, independently test the frozen integration
revision, and project confirmed results. The GitHub evidence adapter reads
existing review, protection, merge and check records. Human acceptance of the
tested artifact and approval of the delivery supervisor's activation remain
separate. Preserve held work, refusals, historical replies and uncertain
receipts. Retain the old writer's state and prove rollback under exclusive
ownership.

Before switching, compare the same observed watermark and reconcile any
differences or uncertain effects. Check which fields and prior effects the
selected shadow mode covers. Collect independent evidence for anything outside
that comparison, including native approvals, permissions, candidate and branch
policy, worker isolation and representative headroom. Use a fresh grant for
the tested package, private binding, project and generation. An assessment-era
grant is scoped to the assessment service. See [reviewed maintenance](maintenance.md)
for project-specific standing authority after enrollment.

## Predecessor assessment service

The configuration and commands below describe the assessment service retained
for comparison and rollback.

The live policy accepts a bounded, read-only evidence check from an approved project binding. It requires a newly posted, exact question from the configured service account or a single fresh, unedited, matching request from the owner. The worker receives the pinned check and its reservation. Tracker text never becomes executable instructions. It can report a finding, a failed check or a hold. The service posts one attributed result with evidence references and verifies the new comment through a separate read. It preserves the board stage and ownership. Implementation, acceptance, spending, promotion and deployment need their own authority. The command does not interpret a general chat or a changed ticket as permission for these operations.

## Prepare the operator files

Keep a private directory (mode 0700) outside all repositories. Give the registry and authorization records mode 0600. Its top level maps project codes to these records.

- `repository`, `queue`, `checkpoint` identify the repository and previous journal. Preserve its raw digest. For a stable comparison ignore only the old monitor's per-poll generation token. Compare issue revisions, status mappings, claims, reviews, pending decisions, worker receipts and out-of-band holds separately.
- `gate` and `interlock` each pin an operator-controlled verifier by absolute path and content digest. The approval verifier authenticates the original direct decision and independent record, returning the current document digest as JSON. Bind `handover` and each route's `approval` to the full recorded metadata, including the approval document path. Neither verifier may take commands from a ticket.
- `jira` binds site and project IDs, two distinct accounts, owner mapping, active and excluded status IDs with exact names, a protected credential reference, working directory and authenticated writer connection. Distinguish project permissions, credential scope and board access. Independently inspect the board if the issue client lacks board access.
- `native` binds worker capabilities to distinct live sessions, workspaces, terminals, panes and roots. Replacing a session requires checking previous receipts before rebinding.
- `policy` specifies project, holds, human-only stages, verified completed dependencies and routes. Each route binds immutable issue ID, previous comment IDs, expected links, prerequisites, stages, approved evidence files and optional clean commit, capability owner, criterion and fixed check. Unknown statuses, unverified prerequisites and ambiguous replies cannot dispatch.

## Assessment service comparison and switch

Run `python3 -B -m ai_squad.v2.service shadow /absolute/private/registry.json` from the frozen source tree. Inspect the watermark, access, decisions, verified routes, proposals and capabilities for each project. The comparison has no send or tracker write. A successful command alone does not establish readiness. Require independent review, passing current checks, immutable verification, spare host capacity and tested recovery. Show the exact candidate and evidence before requesting authorization.

1. Under a project writer lock, inhibit restart and stop the old writer. Confirm no active process remains and reconcile the final checkpoint. Save the former launch files, journals, bindings and evidence privately. Freeze if inputs changed.
2. Initialize a fresh project ledger once using `Ledger(private_project_directory, project_code)`. Never initialize over a missing or damaged live ledger. The operator's separate `authorization.json` must bind the project, revision, package, binding, original decision, evidence and previous checkpoint. The pinned interlock must independently return that exact record plus an affirmative `exclusive` field after checking ownership and inhibition. Absence of either record prevents delivery.
3. Start one `python3 -B -m ai_squad.v2.service serve /absolute/private/registry.json` under the host supervisor. Monitor service health externally and keep diagnostic output private. Verify an ordinary tracker event through its native turn, exact result and board readback. Confirm no extra effect on a later scan.
4. On failure set the project's `stop` file, wait for the writer lock and remove its authorization. Reconcile every reservation, native attempt and tracker effect. Restore the previous writer only once those effects are accounted for and it cannot replay them. Retain the stop marker, journal and rollback copy. After success retire only the superseded startup hooks and unreferenced disposable files.

## Paired comparison

The private `predecessor` record is an independently normalized observation of a completed incumbent scan. Bind the project and stable checkpoint, full tracker watermark and secondary receipt inventory. Include an item per observed card, including cards filtered by a verified hold. Record the native revision, normalized issue digest, action, target, reason, explanation and receipt references for every previous revision. Use null action and target for a deferred decision.

The shadow reader checks the real journal identity, settled operations and receipt bindings, then compares both policies on exactly the same issue snapshot. A stale observation fails closed. A different decision returns the field-level pair and a failing exit code. A reservation from the earlier system prevents another assessment on that observation even when its native ID format is different. Keep this export private. Reconcile every discrepancy and make a fresh comparison before switching.

For every item with a prior receipt, export the immutable issue ID and the ordered comment IDs visible at the checkpoint. Fence all those trigger IDs using the same project, issue, trigger and operation key used by the new writer. An update to another field must never turn an old comment into a new request. Missing trigger evidence leaves that item in readback.
