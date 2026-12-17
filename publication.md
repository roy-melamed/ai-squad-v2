# Opt-in repair publication

`Publisher(github, engine, policy, permitted)` is a trusted publication adapter.
The supervisor supplies an exact `publish` job reserved once in the ledger,
with worker `publication`, candidate SHA as `revision`, original stage
baseline as `packet.input_revision`, and the terminal verified repair receipt
as `packet.repair`. The current project, repository, generation, issue,
criterion, stable reservation and worker binding must agree. Publication
supplies one open pull request for independent review. Review, integration,
testing, human acceptance and release retain their separate gates.

`ready(job)` reads the checkout, verifies the writer and stage, and checks
that the branch and PR are absent. `submit(job, current)` rechecks local
package bytes, scope, writer and stage and runs the pinned scanner before
each write. The last callbacks before each write are `current()` and
`permitted(job)`, both of which must return exactly `True`. A successful
submission returns a receipt only after independent native readback.
The dispatcher must direct every previously attempted reservation to
`readback(job)`. An incomplete Git object sequence, ref creation or PR
creation can require reconciliation.

## Private policy

| Field | Required value |
| --- | --- |
| `author` | Dedicated publisher's verified numeric GitHub user ID. It must differ from configured reviewers. |
| `credential`, `credential_sha256` | Absolute private JSON token file and its exact-byte SHA-256. Use a separate repo-scoped publisher credential with content and pull request write permissions. The authenticated repository listing must contain exactly the configured repository, and the write account must have push access without admin rights. |
| `checkouts` | Absolute private checkout parent for the trusted command worker's source-only repair packages and provenance records. |
| `scanner` | `{"path":"/private/bin/publication-scan","sha256":"<executable digest>"}`. Use a separately trusted scanner under deployment isolation. |
| `routes` | Outcome keys mapped to objects containing exactly `criterion`, `base`, `prefix`, `worker`, `principal`, `paths` and `max_bytes`. The baseline is the original stage SHA. The branch is `prefix + candidate SHA`. Use the same prefix as the protected stage adapter. The worker and principal pin the verified repair binding. The explicitly listed tracked paths and aggregate bytes bound what can leave the checkout. |

The scanner gets JSON on stdin with `project`, `outcome`, `revision`,
`reservation` and `package`. The package includes the exact base tree,
base64 changed blobs, tree entries and fixed commit metadata. Its response
contains exactly `{"approved":true,"digest":"<dispatch.digest of input>"}`
on success. The scanner must enforce the project's source, secret and
private-data policy on this exact payload. Run it under independently
enforced isolation with no publisher token, worker credentials or unnecessary
network or filesystem access. The launcher supplies an empty environment.
A scanner exit, digest mismatch or refusal prevents the pending write.

## Supported publication

The package must be a private, clean source-only command-worker checkout.
Its deterministic package directory and provenance record must match the
approved repair. The commit is a direct single child of the configured
stage baseline, with the command worker's fixed attribution and message,
matching UTC author and committer timestamps, and only modifications to
the allowed tracked text files. Mode changes, additions, deletions, symlinks,
non-UTF-8 source and out-of-scope paths are rejected.

GitHub Git Data requests create content-addressed objects. The adapter
passes the validated commit message verbatim, including its final newline,
to the scanner and GitHub. Scanners must hash that message as received.
The adapter requires exact tree and commit SHA responses and reads the remote commit
before attempting a create-only branch request. It then creates one PR
against protected `stage` in the same repository. No ref update, force
operation or branch deletion is available. If GitHub serializes a commit
differently, the operation stops before ref creation. A timeout may leave
objects or a branch in place. A later scan performs readback only and
preserves the local checkout.

Readback checks the exact ref, open PR, reservation marker, author, both
repository IDs, head and base revisions, and freshly protected stage.
The returned evidence is the verified PR URL. Installation, identity setup,
scanner qualification, live API interoperability and activation require
separate verification. The tests use local temporary Git repositories,
a scripted scanner and injected transports.

### Dedicated publisher App

The live supervisor requires `app_identity` in both publication and stage
policies. The token-only option is for the standalone publication adapter.
Both use the same pinned publisher credential path. The file holds numeric
`app` and private `pem` fields and the publication digest pins its exact bytes.
Verify the App ID, installation, owner and slug as for review. Its author is
the verified bot's numeric user ID. This separate App must have only content
and pull request write access plus metadata read. Verify one selected
installation, a different App and actor from review and no protection bypass.
The service mints a token for one repository and checks that scope before use.
Keep both keys and the GitHub reader outside worker sandboxes.

Before merging, the supervisor rechecks strict server-side protection after
checking the tracker and grant. The GitHub merge call leases the reviewed head.
The current stage must be its sole parent. With strict up-to-date checks,
no rewinds and no bypass, a concurrent advance makes that head ineligible.
An uncertain response stays reserved even after a rejection. Retest requires
the exact two parents, tree, review and checks on the integrated commit.

When review rejects a change, retain its findings and PR reference. The next
bounded repair starts from the same authorized stage baseline in a fresh
checkout. Configure `repair_jobs` in the command profile as a map from
allowed reservation IDs to the corresponding source_repair records instead
of one source_repair record. Only a matching record can run. The reviewer
may use a fresh session to assess a corrected head. A changed stage after a
failed frozen test needs a new authorized baseline before further publication.

### Automatic stage destination

A repository administrator must separately authorize and verify an active
repository branch ruleset with the update restriction, include pattern
`~ALL`, and sole exclusion `refs/heads/stage`. Supply its numeric ID as
`stage.destination_ruleset`. Only the repository administrator role may
have a bypass on that rule. The publisher App must have no bypass. This
affects other writers on every non-stage branch. Review the impact before
applying it. The adapter never edits rulesets. Without this server-side
constraint leave automatic merging disabled. The merge endpoint can lease
the head but does not lease the destination if someone retargets a PR.

GitHub can omit bypass actors from an ordinary observation. Configure
`stage.ruleset_reader` with the absolute `executable` and `sha256` of an
independent, protected policy reader. This command accepts only the bound
owner/repository and a positive ruleset ID. Require a fixed allowlist,
authenticated GET on the exact repository ruleset endpoint and the complete
JSON response on stdout. Isolate the policy credential separately from the
supervisor, App keys, normal observer, worker accounts and checkouts. Permit
only these policy queries. Never supply the credential via argv or output.
Missing bypass information is unknown and blocks readiness. The publisher
and reviewer Apps need no administration access.

### Review an existing change once

A new authorized generation may bind an existing, open, same-repository pull
request to one outcome. Use this only after reconciling the actual author,
existing work, scope and prior effects. The optional top-level `adoptions`
map is keyed by outcome. Each entry contains `author_principal` (the verified
original implementation identity) and `pull`, with exactly these fields.

| Field | Meaning |
| --- | --- |
| `number`, `author` | Positive integer PR number and original GitHub author ID |
| `ref`, `head` | Exact source branch and single direct child commit of stage |
| `base`, `criterion` | Approved stage baseline and criterion matching the ordinary publication route |
| `principal` | The distinct technical reviewer bound to the review App |

Keep the ordinary publication, review and protected stage configuration.
Only the pinned technical reviewer may have the review capability. Give the
reviewer an isolated read-only source at the exact head with its parent
available. No previous review counts as a new worker result. Preview checks
the remote candidate before proposing review. Delivery checks again before
provision and dispatch. A mismatched or unavailable change cannot fall
through to ordinary assessment, repair or publication.

The reviewer must explicitly authorize approval on that head. The original
author is excluded from review and frozen testing. A rejected candidate
follows the ordinary bounded repair path from the pinned base. A correction
must be a new commit and uses the configured publisher. Read back any
uncertain effects before proceeding. Reconcile any prior PR separately.
No branch cleanup, approval of changed work or live permission follows
from adding this entry.
