# Delivery supervisor

The opt-in supervisor replaces the assessment process under the existing private
root. Installing this code grants no live access. Complete the [handover](HANDOVER.md)
comparison, independent review, testing, headroom and rollback checks first.
Each project needs a separate grant for the tested revision and evidence.
An explicitly enrolled project can use [reviewed maintenance](maintenance.md)
to derive that grant within its existing permissions. Otherwise obtain a
new owner decision. Preserve the old journals and inhibited launch
configuration. Never run these commands against a live registry as a rehearsal.

## Private registry and state

Keep the registry directly in the existing supervisor directory (0700), with
owner-only files (0600). Its JSON object contains a positive integer
`capacity` and a `projects` object keyed by project code. Each binding contains

* `engine` with project, repository (`owner/name`), generation (fresh 64 lowercase
  hex characters), approval (interview digest for new work), human (verified Jira account ID),
  coordinator, max_repairs, capacity, next_check_seconds and investigation_seconds.
* `jira`, `worker` and `github` according to the module descriptions for
  [DeliveryJira](ai_squad/v2/delivery_jira.py),
  [EphemeralWorker](ai_squad/v2/ephemeral.py) and
  [GitHubIntegration](ai_squad/v2/integration.py). Bind the same project,
  repository and generation throughout. Jira must know every projected worker
  and coordinator. The engine and worker capacities must agree. Set the lease
  duration above the poll interval plus the measured worst-case scan and
  operation times. Isolate each trusted executable, account and workspace using
  deployment controls. The worker adapter cannot confine an executable.
* `prd` and `handover` with verified metadata, `gate` and `interlock` with
  absolute `path` and SHA-256 `digest` of each trusted Python verifier.
* `queue` and `checkpoint` for the old monitor, `predecessor` equal to
  `dispatch.digest(Ledger.rows())` of the assessment ledger in the project
  directory, `holds` identical to Jira holds, and `watermark` from a matched
  DeliveryJira snapshot. Preserve pending, refused, human-only and external
  holds even for keys omitted from the current routing table. For subsequent
  generations pin `history` to the digest returned by
  `delivery_service.history(state, binding)` and retain all its holds. Earlier
  delivery attempts and decisions remain ineligible for replay.
* `comparison` is the independently recorded predecessor decision set described
  below. If an archived ticket cannot be queried, explicitly list its key in
  both `archived_holds` and `holds` and leave it out of the routes. Carry its
  original decision and evidence in the operator archive.

### Optional acknowledged-work status mapping

Set `jira.active_by_phase` to map acknowledged work phases to configured Jira
status IDs, for example `{"repair":"25","review":"26","test":"27"}`. Supported
phases are `assess`, `repair`, `review`, and `test`. Omitted phases use
`jira.states.active`. The delivery engine supplies the phase in the active
projection after a verified acknowledgment. Pending, held and investigation
states keep their own mappings. Human acceptance keeps its separate mapping.

Each target must be in `jira.active`, outside excluded and human-only statuses,
and distinct from the acceptance target. Verify native names, nonterminal
categories and available transitions for the private binding. The phase map
is covered by the signed marker and split-operation reservation evidence.
Changing it requires a reconciled binding and fresh authorization. Existing
bindings without the map retain their active status and marker format.

### Optional automatic intake after assessment

Set the project binding's `intake` object by immutable Jira key. Each entry
contains the absolute `path` and exact-byte `sha256` of an owner-only plan.
The activation grant binds the whole project configuration, including these
pins. The plan binds the project, repository, specification digest, generation,
immutable issue, original saved assessment route, both exact terminal receipt
digests, and the new candidate, criterion and expected behavior.

Intake requires a settled assessment and its verified reporting receipt.
The assessment's old revision is its observation digest. New work uses
the planned candidate. The plan must verify a changed pin at the original
content path, a distinct source commit, or a distinct criterion whose expected
behavior is one complete sentence from the verified internal specification. The recorded
legacy instruction stays bound to the prior route and receipt. The prior
disposition must be `awaiting new evidence` or `already reserved`. Jira text, comment timing, and a generation or name change
supply no material evidence. The supervisor verifies the pins at comparison,
admission and effect checks. Unavailable evidence holds the route and its
dependencies. Existing holds, questions, receipt fences, and activation
requirements continue to apply.

Predecessor receipts are indexed by immutable Jira issue ID for every binding.
A key change holds the known issue for reconciliation. Duplicate configured IDs
fail verification. Legacy bindings that omit both `intake` and
`predecessor_issues` retain key-based holds when the historical ID is unknown,
including archive-only holds. Their existing no-replay checks still apply.

Either optional field opts into strict identity verification. Supply
grant-bound `predecessor_issues` for historical dispositions or declared
holds without a receipt identity, including archive-only holds. Each entry
maps the historical key to an independently verified immutable ID and must
agree with existing receipts. Missing or malformed identity evidence fences the
project. Shadow, restart, and effect admission use the same identity checks.

The shadow report retains differences from the predecessor for independent
review. Review the new operation and its authority before accepting a
comparison. Leave intake unset for the legacy policy.

### Optional diagnostic outcomes

Pin `engine.diagnostics` to a list of enrolled Jira outcome keys when those
assignments are offline subchecks. A verified pass or fail, after the assessment
retires, records the actual evidence in a coordinator-owned technical
investigation with a fixed deadline and next check time. A diagnostic result
does not open product acceptance or authorize repair, review or test. A full
outcome retains its normal evidence and repair path. Repeated scans preserve
the investigation and its original times.

### Full outcome after a settled diagnostic

An operator can enroll a new full outcome in `successors` under a fresh
generation. The pinned plan identifies the exact previous project binding,
archived registry, diagnostic journal, immutable Jira issue and terminal
assessment, retirement and final report receipts. It also binds a materially
different approved criterion or a verified distinct revision. Existing
uncertain work, refusals, decisions and other historical holds remain fenced.

For the enrolled issue, the tracker verifies the ordered original signed
markers against the archived receipts. Those markers establish the prior
native status and owner. The new generation starts its own reply window and
receipt history. Missing, edited or foreign markers hold the item. A valid
successor enters the ordinary full-outcome evidence flow with all existing
approval and acceptance requirements. Separate activation authorization and
the original single-writer and rollback procedures still apply.

## Comparison and operation

Run `python3 -B -m ai_squad.v2.delivery_service shadow /absolute/registry.json`
to compare the approved scope, journals and Jira observations. The command
requires a complete predecessor capture. It reports missing routes, missing
prior decisions, changed observations and different proposals. It returns a
nonzero exit on a discrepancy or an unavailable capture. It queries only
configured Jira routes and their declared prerequisites. Keys in prior
reservations, the old monitor's revision inventory, holds and the previous
status report still count when a route was removed. An archived hold stays
in a separate list and cannot become an active route. An awaiting or
previously reserved trigger must remain held or outside delivery authority.

For a read-only candidate manifest at a specific instant, call
`delivery_service.propose(state, binding, observed_at)` with the project
directory as a Path and integer Unix seconds from the paired observation.
The delivery engine runs its normal evaluation with in-memory records. It
captures proposed operations before transport and records unresolved work
as readback. It never assumes a receipt, starts a worker, writes to Jira,
invokes recovery mutations or creates a journal. This comparison covers
one project's initial turn with a broker slot and no active leases.
Separately verify shared capacity, permissions, branch protection and CI.

Collect the predecessor's decisions independently at that same observation.
Store the following exact fields in `binding.comparison`.

* `project`, `repository`, `generation`, `checkpoint`, `predecessor`,
  `watermark`, `observed_at` and sorted `archived_holds` (empty list if none).
* `items` is a nonempty map by issue key. Each entry contains `observation`
  (dispatch.digest of the normalized DeliveryJira outcome including its source
  digest), `status` (native Jira status ID), `owner` (observed role),
  `assignee` (account classification) and `decision`. The source digest binds
  issue fields, configured route and comment history. The reader checks
  native ownership separately from any proposed worker assignment.
* `decision` contains `state`, `owner`, `candidate`, `next_action` and the
  ordered `operations` list. Each operation has `action`, `phase` (null when
  absent), `worker`, `revision` and `disposition` (`reserve` or `readback`).
  Record an empty list when no effect was proposed. Preserve differences
  between the two workflows and explain them individually before cutover.

The proposal's separate `reservations` field contains candidate reservation
IDs and packet digests for audit. A predecessor export cannot include that
field. Never derive prior decisions from the proposal. The independent
interlock verifies provenance and the reviewed comparison evidence.

Under exclusive ownership, after inhibiting the predecessor and verifying the
final comparison, the operator may call `delivery_service.initialize(state, binding)`
once with the existing project directory as a Path. This creates a fresh
`delivery-<generation>` with a manifest, delivery ledger and lease database.
Never initialize on restart. Preserve partial or uncertain state for reconciliation.
The operator installs a private `authorization.json` there containing exactly
`project`, `repository`, `generation`, `approval`, `revision` (40-hex SHA),
`package` (service.package_id()), `binding` (dispatch.digest of this binding),
`checkpoint`, `predecessor`, `decision` and `evidence` (the latter two SHA-256
digests). No assessment-era grant works here.

The independent pinned interlock runs as
`python3 -IB SCRIPT PROJECT GENERATION`. It must authenticate the direct owner
decision, exact installed runtime, whole registry and capacity, original PRDs,
evidence, final predecessor inventory, complete historical holds, unaltered
generation state and non-replay, credentials, exclusive locks and continued
inhibition. Return the exact grant plus JSON boolean `exclusive` set to true
only while all checks pass. This external check is essential for detecting
state rollback, deleted history and operator-side changes. The service invokes
it at admission and again at effect boundaries. Never install a fixture verifier.

With fresh authority the same command accepts `once` for one writable cycle or
`serve` for 30-second polling. Both acquire the same `supervisor.lock` and
per-project `writer.lock` as the previous process. Reservation and readback
survive restarts. Before a writable scan the supervisor inspects pending Jira
operations. A native transition can carry a comment only when its screen advertises
comment addition. Otherwise the writer verifies the transition independently
before posting the comment. A split edit can continue only after the exact native
changelog and durable phase receipt agree, the parent reservation is still
pending and the exclusive grant is reverified. Each missing transition or
comment needs its own reservation. An attempted effect stays readback-only.
The broker rotates admissions and drains readbacks at full
capacity. A project may start at most one new lease per cycle. An unreadable
lease journal reserves its configured quota until reconciled. A root, project
or generation `stop` file inhibits delivery. For rollback stop new delivery,
wait for exclusive ownership, reconcile native worker and tracker effects,
preserve decisions and leases, withdraw the grant and follow the tested
restoration procedure. Never launch a second writer while the first can run.

## GitHub evidence boundary

The adapter performs GET requests only. It requires a submitted exact-head
review from the assigned independent principal and a same-repository,
two-parent merge with the exact baseline, reviewed tree and current protected
branch tip. Classic strict protection must enforce administrator restrictions,
thread resolution, required checks, no force pushes and no deletion. Only a
classic protection HTTP 404 selects the effective branch rules endpoint.
Require deletion and non-fast-forward prohibitions, pull request review rules
with thread resolution and stale dismissal, and strict required status checks.
Missing rules, unsupported last-push approval policy and ambiguous responses
hold verification. The shared-account technical comment protocol is opt-in
and cannot satisfy a formal approval count.

Each configured check must succeed on the PR head before merge and on the
merged SHA afterwards under the pinned GitHub App. PR-only workflows with no
stage runs yield a diagnostic identifying the SHA and missing check names.
A PR reference alone cannot attest to the tree a job actually checked out.
Review and test any workflow change separately. The adapter observes the
current policy and merge record. Independent historical protection enforcement
and original session provenance still require operator evidence. The result
authorizes neither a merge, promotion, deployment nor spending.

### Optional protected development flow

All new effects are off unless enabled by the exact reviewed registry and a
fresh handover. A successful shadow comparison describes initial decisions.
It grants no authority and supplies no proof of deployment.

* For an already published review, the optional project-level `stage` block
  contains `author` (numeric bot account), `credential` (private publisher App key file),
  `app_identity`, `ruleset_reader`, `destination_ruleset` and `routes` keyed by outcome. Pin each route’s `criterion`,
  `base` (input SHA) and branch `prefix`, for example `work/fix-`. The
  full head SHA must follow the prefix. Only the literal non-default branch
  `stage` is eligible. Require at least one formal approval by a distinct
  reviewer, strict required checks, resolved threads, a clean PR against
  the exact base, one direct child, and a protected merge commit. The
  approval and verified reservation must agree. Grant the writer no bypass.
  Verify that CI runs on the resulting stage commit before enrollment.
* For local source repairs, additionally configure [publication](publication.md)
  and `review_app` together. Match the publication author and each route
  exactly to stage. Configure `review_app` with `author`, `principal` (the
  independent reviewer in github.reviewers), `key` (absolute private JSON
  file with numeric app and PEM string pem), and `identity` (app, installation,
  owner numeric IDs and slug). Verify the App account and its authorized
  repository selection before handover. Default permissions are metadata read
  and pull request write. A recorded approval may still leave the repository
  requiring a review from an identity with write access. Only after explicit
  authorization, set the optional boolean `require_repository_write` on
  `review_app` and grant that App Contents write as well. This requires
  separate publisher and reviewer Apps. The reviewer token can modify
  repository contents. It is restricted to one repository and the supervisor
  uses it only to submit the exact approval. Keep branch protections and verify
  the repository's actual review decision. Never retry an uncertain review. No
  worker receives a token. Keep the trusted supervisor, signing key, publisher
  and scanner inaccessible to native commands. The App signs a verified
  verdict and cannot supply a missing review or establish worker independence.
* On the command reviewer only, enable `review_submission` to require the
  explicit local PASS marker bound to reservation and SHA. A verified
  publication URL goes into the review packet. Keep original and remote
  receipts distinct. For a publicly readable repository the trusted test
  provisioner can use `fetch_public_stage` with `offline_source` to fetch
  the exact frozen merge into a fresh directory. It checks parents, tree and
  manifest before giving the test worker a read-only copy. Native workers
  still run without network access. Private sources require a trusted mirror.
* Map `jira.queued_by_phase` keys `review` and `test` to the native review and
  ready-for-testing IDs. Use `active_by_phase` for acknowledged operations.
  Verify every transition and category in the deployment.
* Publication, formal review and stage merge are separate durable operations.
  A lost response permits readback only. Interrupted object creation, changed
  base, a rejected candidate needing a new baseline, or a merge without
  stage checks needs reconciliation. Preserve prior PRs, failed work and
  credentials. Check for competing open work before enrolling any route.
  This flow cannot adopt an arbitrary open branch, replace it, approve
  human evidence, promote, spend money or deploy.

## Restricted repository reader

An operator can set `github.credential` to a private executable and
`github.reader_sha256` to its lowercase SHA-256. The optional transport
verifies and runs the same open file with an empty environment. Keep its
credential outside the worker and supervisor files. Pin a separate executable
for each repository and restrict the credential service to evidence reads.
The executable receives a JSON object with exactly `repository`, `method`,
`path` and `body` on standard input. Return a JSON object containing exactly
`status` and `data`. Return the complete native object or list on success
with HTTP 200. A real missing resource can return HTTP 404 for REST.
Reject pagination, redirects, unexpected resources, permission failures and
incomplete responses. Failures must never cause fallback to a write identity.

Only fixed repository, branch, commit, check, pull request, ref and bot
identity reads are supported. The sole allowed POST is the literal
review-thread query from the stage adapter with bound repository variables
and a positive PR number. Check the same restrictions inside the executable,
including the exact bot logins. Reject all other requests before transport.
Use a separate restricted policy reader for the complete ruleset bypass list.
The reviewer and publisher remain separate from both read capabilities.

To start an outcome with fresh review of an existing PR, pin the exact
[existing change](publication.md#review-an-existing-change-once) in the private
registry before comparison. Verify the proposed first action is review.
Changing the source or grant requires a new comparison.

### Revalidation during delivery

The supervisor compares the current Jira issue with the exact observation admitted
for each new worker operation. A missing or edited decision stops dispatch.
Already reserved work with an uncertain result remains pending for readback.

For App submissions, protected integration verifies the exact approval text,
review reservation and commit again. Before starting a frozen test or continuing
an interrupted acceptance update, the supervisor reconstructs the review from
the journal and checks the full integration proof against GitHub. If the proof
disappears before a test assignment, the dispatcher retires only its unused
provision. A confirmed cancellation frees capacity for other work. A new
provision requires current proof and a distinct reservation. An uncertain
assignment cannot be treated as an unused provision.

An unchanged candidate can request acceptance using its matching successful
assessment and confirmed retirement. This excludes diagnostics and outcomes
that went through repair, review or integration.

### Recovering from failed required checks

Set `engine.repair_failed_checks` to `true` only with a verified publisher,
reviewer and protected stage adapter. The default is off. This setting
requires a reviewed binding and a new handover decision. Include enough
repair capacity and a worker profile that accepts the next attempt.
A new publication requires the usual privacy scan and a fresh review.

A required check can fail after an independent review has passed. Before
reserving a merge on a published repair, the supervisor verifies the open PR,
publisher, source commit, protected base, review and complete required check
set. A completed failure from the configured check provider is evidence for
another bounded repair. Missing approvals, pending checks, cancelled runs and
unknown results never supply that evidence. An uncertain merge stays in readback.

The journal keeps the failed check identities for replay. Before provisioning
and sending the correction, match the current failure against that record.
A changed result calls for reconciliation. Start the correction from the
unchanged protected base and retain the rejected candidate in the exclusion
list. The existing repair limit applies. Exhaustion opens an investigation.
A previous approval cannot carry over to the new head.

## Require evidence for each acceptance criterion

A successful test run describes the checks it ran. For each protected stage
binding, set `acceptance.directory` to an absolute private directory and
`acceptance.requirements` to a map of outcome IDs to ordered, distinct,
human-readable check names. Include every authorized outcome except held
and diagnostic routes. For example, list the simulation and the external
round trip separately when both are required. Freeze this in the reviewed
binding before activation. A service with a stage binding needs this
configuration to upgrade. Preview the migration before switching writers.

The independent verification adapter owns the directory. Keep it outside
candidate checkouts and inaccessible to untrusted workers. It must verify
each observation and its source before attesting. It can verify retained
artifacts without replaying an operation. Publish, replace or withdraw evidence only while
holding the same exclusive project `writer.lock` as the supervisor. Store
redacted evidence as immutable, nonempty private files up to 16 MiB each,
named by lowercase SHA-256 of their contents. Keep the directory dedicated
to evidence so unrelated file changes cannot interrupt a comparison. Atomically write
a private `<scope>.json` with exactly these fields.

```json
{
  "scope": "<digest>",
  "checks": {
    "simulation": {"status": "pass", "artifact": "<sha256>"},
    "external round trip": {"status": "pass", "artifact": "<sha256>"}
  }
}
```

Compute `scope` using `dispatch.digest([engine["approval"], names, job, receipt])`
with the frozen name list and the complete logical journal entries. This binds
the approved specification, project, worker, session, revision and result.
The digest provides integrity. The adapter and directory isolation provide
provenance. Never issue a live check from a stub, a model assertion or the
test exit code alone. A missing adapter leaves the outcome under investigation.

The service rechecks the record and artifacts on each scan. Missing coverage
opens one coordinator investigation without running tests again or asking
for acceptance. Changed evidence invalidates the previous question. The
same checks apply during read-only comparison. The comparison decision
includes a coverage digest of the ordered names, assessment and test
proofs, last result and question, including during pending Jira recovery. No evidence file grants
spending, release authority, or permission to run a new test.

## Interviews and epics

Follow [the planning skill](skills/squad-it/workflow.md). New delivery projects
use `initialize(state, binding)`. The explicit historical import mode is only
for reconstructing existing deployments. It preserves old receipts. It cannot
convert an archived decision into a new interview.

* The existing `prd` storage slot now holds a private interview reference with
  `kind: interview`, absolute `path`, `repository` and file `sha256`. The file
  contains `schema: grill-me/1`, project, repository, verified owner ID, the
  internal specification, an empty list named `open` and nonempty `rounds`.
  Each round binds questions, answer, author and unique native source.
  The pinned operator adapter receives `--interview PATH`. It must authenticate
  the original exchange, check every material answer and its interpretation,
  and return the canonical JSON digest of the verified brief. Do not use
  a tool that simply hashes its input. The adapter and source records are
  outside worker control. Use the same reference for an interview covering
  handover planning. Runtime grants are still independently verified.
  Alternatively set `gate.interviews` to the channel adapter's private,
  read-only export directory. Use the canonical digest of the ordered array
  of repository, project, owner and list of native source IDs as the JSON
  filename stem. Each verified export includes project, repository, owner,
  exact rounds, resolved and revoked flags, and the digest of the interpreted
  brief in `brief`. Only the trusted channel adapter may create these records.
  The scheduler checks revocation on each verification.
* Create one dedicated Jira epic per outcome and set each task's parent.
  Discover and verify the technical completion status in the Done category.
  Explicitly exclude all human or release statuses from automation through
  `human_only`. Configure the epic in the project registry before comparison.
  For example, one project could use the following binding fragment.

```json
{
  "epics": {
    "ABC-1": {
      "id": "101", "type": "7", "complete": "25", "agent_role": "worker",
      "children": {"ABC-2": "ui", "ABC-3": "api", "ABC-4": "internal"}
    }
  }
}
```

Every active technical route appears exactly once. `both` requires the API
example and the browser image. Technical coverage applies to internal tasks too.
A migrated task may bind its prior content and comment digest in `migrated`.
A reviewed migration may pin the digest of its previous epic description in
`previous_description`. An unrelated description is never replaced.

For each demonstrable outcome the trusted test adapter saves a sanitized
`<scope>.example.json` in the private coverage directory. The canonical scope
is the digest of the ordered project, repository, generation, specification
digest, child key, candidate, verified last result and demonstration kind.
Include `scope`, `redacted: true` and `mode` (live, offline or simulated).
The `api` object has method, path, payload, status and result. Browser captures
supply `source: browser` and `png` equal to the SHA-256 filename of the private
image. Capture only non-sensitive examples. String filtering is an additional
check and cannot sanitize arbitrary data or inspect screenshot pixels.

The writer checks actual Jira membership, frozen proofs and image bytes.
Reservations survive a lost response. Reconcile missing receipts before
another attempt. An epic review is a request for the owner's decision,
never an automatic acceptance, release or permission to spend.

### Superseding an unpublished local repair

The optional engine map `local_rework` binds an issue to the SHA-256 of the canonical
JSON array containing the original repair job and its observed receipt. Only use it
after an independent investigation confirms a local defect, no publication or
other side effects, and no policy refusal. Preserve that investigation and the
replacement package in the operator evidence. Compare the change and get a
fresh activation decision before enabling it. A ceiling of two allows only the replacement. Set the ceiling to three in
a separately verified binding to leave room for one further correction after
a failed review or check. The exclusion still applies only to the original
unpublished attempt. The dispatcher keeps the failed review and publication,
restarts from the authorized base and requires fresh review and checks.
A second rejection exhausts the allowance. Uncertain publication, refusals
and changes to the original receipt remain blocking.

The first attempt must have passed and retired, or stalled with a matching
acknowledgment and a closed native mailbox. A timeout is insufficient. The
dispatcher preserves the original receipt and excludes the discarded candidate.
It provisions a fresh session from the pinned base. Publication, independent
review, protected checks, integration, testing and evidence gates still apply.

### A new finding after the repair limit

A failed review at the limit opens an investigation. Keep the original PR and
verdict. If independent diagnosis identifies a distinct correction, an operator
can bind one additional repair to that specific rejection in the next verified
release. Set the optional engine map `review_corrections` for that issue to
the canonical digest of the array containing the publication receipt, review
job and failed review receipt. Include the diagnosis and reviewed changes in
the activation evidence. Keep the original repair limit and give the worker
a fresh lease for the next attempt. Never combine a correction with a review
supplement for the same issue.

The dispatcher checks for the corresponding recorded exhaustion, carries
forward the rejection and starts from the original protected base. All review,
testing and publication gates still apply. This cannot resume a refusal, an
uncertain delivery, a failed test or another failed correction.

### Interrupted review setup

A reviewer setup that never completed can be replaced once. Bind
`engine.review_setups` for the affected outcome to the canonical digest
`_key(original_provision_job)` through the normal compared switch.
The original reservation stays pending in the journal. Both comparison and
delivery require the exact first review setup, a claimed and closed lease,
a dead process, no response and no work or retirement request. They check
this on every scan. A fresh setup uses a different identity. The actual
review still has one reservation. A timeout, an acknowledged assignment,
a refusal, a guarded supplement or a second setup loss cannot use this path.

### A correction after an interrupted local repair

A frozen build may have an earlier local repair that stopped after acknowledging
work. The supervisor rechecks the archived worker database on each comparison
and scan. It requires the exact acknowledgment, a closed lease, a stopped
worker, a recorded investigation and a replacement that references the same
approved local repair decision. The original attempt must never have reached
publication. Its acknowledgment stays in the journal. A missing database, a
live worker, any other uncertain operation or a refusal keeps the item held.
All checks on the later protected merge and its failed verification still apply.
