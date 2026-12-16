# Delivery supervisor

The opt-in supervisor replaces the assessment process under the existing private
root. Installing this code grants no live access. Complete the [handover](HANDOVER.md)
comparison, independent review, testing, headroom and rollback checks first.
Each project requires a separate new owner decision binding the tested revision,
expanded capabilities and evidence. Preserve the old journals and inhibited launch
configuration. Never run these commands against a live registry as a rehearsal.

## Private registry and state

Keep the registry directly in the existing supervisor directory (0700), with
owner-only files (0600). Its JSON object contains a positive integer
`capacity` and a `projects` object keyed by project code. Each binding contains

* `engine` with project, repository (`owner/name`), generation (fresh 64 lowercase
  hex characters), approval (PRD digest), human (verified Jira account ID),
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
* `prd` and `handover` with full approved metadata, `gate` and `interlock` with
  absolute `path` and SHA-256 `digest` of each trusted Python verifier.
* `queue` and `checkpoint` for the old monitor, `predecessor` equal to
  `dispatch.digest(Ledger.rows())` of the assessment ledger in the project
  directory, `holds` identical to Jira holds, and `watermark` from a matched
  DeliveryJira snapshot. Preserve pending, refused, human-only and external
  holds even for keys omitted from the current routing table. For subsequent
  generations pin `history` to the digest returned by
  `delivery_service.history(state, binding)` and retain all its holds. Earlier
  delivery attempts and decisions remain ineligible for replay.
* An optional `comparison` maps every routed issue key to its independently
  normalized initial disposition (`assess`, `decision` or `held`). Supply it for
  the paired initial comparison. Without it `matches` checks the snapshot and
  journal pins only. Shadow does not simulate or settle missing evidence.

## Comparison and operation

Run `python3 -B -m ai_squad.v2.delivery_service shadow /absolute/registry.json`
to compare the approved scope, journals and Jira observations without initializing
a writer, starting a worker or posting a change. Explain every difference.
Separately inspect native approvals, prior deliveries, immutable candidates,
permissions, branch policy and CI. The initial shadow classifications address
new generations only. They cannot reconstruct a previously running delivery.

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
survive restarts. The broker rotates admissions and drains readbacks at full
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
