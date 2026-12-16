# Running a disposable command worker

This Linux adapter starts a fresh trusted process for one provision, one work
operation and retirement. It never opens a standing pane. The test commands
below use local scripted CLIs and temporary Git repositories. They make no
provider requests.

```sh
python3 -m unittest discover -s tests -p test_ephemeral.py
python3 -m unittest discover -s tests -p test_command_worker.py
```

## Deployment boundary

Keep delivery disabled until independent review, measured capacity, the
project's handover checks and the owner's exact activation decision. The
worker cannot authorize an operation. Only a fenced dispatcher with a durable
reservation may call it. An operator must independently verify the account
behind each principal and its allowed capabilities. New aliases for the same
account cannot supply independent review.

Use a dedicated unprivileged service identity, trusted installed toolkit
and interpreter, immutable executable pins, separate credential homes per
principal, and an externally enforced sandbox. Confine each native command
to its own working files, allowed checkout and necessary credential access.
Keep the dispatcher journal, registry, other checkouts, metadata, other
projects and unrelated secrets inaccessible to the native command. The wrapper
checks file permissions and uses a fresh working directory and environment.
A process running under the same UID can still change permissions or read
other files unless the deployment enforces isolation. Disable network access,
untrusted hooks, ambient tools, paid usage and deployment privileges.
Treat transcripts as sensitive and retain them privately for reconciliation.

## Configure one capability profile

Install the reviewed package into a private Python environment. Write a
private JSON file, mode 0600, with the following shape. Use a trusted CLI
binary or a reviewed executable script at an absolute, non-symlink path.
Pin the lowercase SHA-256 of its bytes. Replace every placeholder before use.

```json
{
  "project": "demo",
  "repository": "example/repo",
  "generation": "grant-1",
  "worker": "checker",
  "principal": "checker-account",
  "capabilities": ["assess", "test"],
  "kind": "jsonl",
  "argv": ["/private/bin/checked-cli", "run", "--json"],
  "sha256": "<native executable digest>",
  "timeout": 120,
  "checkouts": "/private/demo/grant-1/checkouts",
  "sessions": "/private/demo/native-threads",
  "offline_source": "/private/demo/source"
}
```

Create the private directories with mode 0700. Use one durable sessions
registry for the project's worker profiles. Keep a separate checkout root
per project and grant. Bind the wrapper to the configuration by hashing its
exact bytes. A minimal executable wrapper, mode 0700, looks like this.

```python
#!/private/venv/bin/python -I
from ai_squad.v2.command_worker import main
main("/private/demo/checker.json", "<configuration digest>")
```

Pass the wrapper path and **wrapper digest** to the process adapter. Configure
additional capabilities with distinct verified principals and pins. The
exchange timeout must accommodate command runtime and checkout checks. The
lease lifetime also needs to cover the intervals between scans.

```python
from ai_squad.v2.ephemeral import EphemeralWorker

pool = {
    "project": "demo", "repository": "example/repo", "generation": "grant-1",
    "capacity": 1, "timeout": 180, "lease_seconds": 600,
    "profiles": [{
        "worker": "checker", "principal": "checker-account",
        "capabilities": ["assess", "test"],
        "executable": "/private/bin/checker-wrapper",
        "sha256": "<wrapper digest>"
    }]
}
# Provision the private journal once before any writer is enabled.
worker = EphemeralWorker("/private/demo/grant-1/workers", pool)
```

On all subsequent starts pass `existing=True` with that exact pool and
directory. A changed pin requires a reconciled new grant. Never recreate
missing state, retry a lost operation or switch profiles after a refusal.
A clean retirement retains the lease evidence. An interrupted supervisor or
unresolved command requires readback and an investigation.

## Prepare exact checkouts

The operator supplies a trusted, clean, private standalone repository. Its
origin must equal `https://github.com/<repository>.git`, with no embedded
credentials. Use ordinary local Git configuration, no active hooks, submodules,
symlinks, object alternates, shared worktrees or extra files. Protect the
source from concurrent changes. Each job must match the full commit SHA.

* With `offline_source`, the operator pins the absolute path to the private
  local source. Keep its HEAD at the authorized input commit. Provision
  fetches only the requested local commit into a new empty repository and
  checks it out detached. No remote is contacted. Read-only phases remove
  write permissions throughout the copy. Repair gets its own writable copy.
  Only a new writable offline copy receives a repository-local Git identity,
  `Local repair worker` with `repair-<first 16 provision ID digits>@workers.invalid`.
  This allows local commits without borrowing anyone's global identity. It
  grants no authority and provides no proof of reviewer identity. The worker
  must still create a clean, changed, single-parent child commit.
  A later phase in the same scope can copy that candidate from the recorded
  repair checkout if its references include the repair evidence. For a
  distinct frozen integration commit, first supply the verified integrated
  HEAD through the trusted offline source. Missing commits hold the action.
* Without `offline_source`, prepare a fresh checkout at
  `checkouts/<provision job ID>` before authorizing that operation. Use the
  planned reservation ID from the dispatcher. Set the root mode to 0700 for
  repair or 0500 for assessment, review and test. Remove every write bit in
  read-only trees, including Git metadata. Each checkout belongs to one job.

Preserve unsuccessful copies and uncommitted changes for investigation.
Never use a live product checkout as a worker directory.

## Native protocol and optional Codex profile

The generic executable receives the work job as JSON on stdin. Its static
optional arguments are limited to `run`, `--json` and `-`. It emits JSON lines
on stdout in this order.

1. `thread.started` carries a fresh `thread_id`, the configured `principal` and
   the reservation `id`. The wrapper durably claims that native thread.
2. `turn.started` permits a received acknowledgment. This alone cannot pass.
3. One completed agent message carries a structured result. The event's
   `type` is `item.completed`, its `item.type` is `agent_message` and
   `item.text` is a JSON string containing exactly `id`, `revision`,
   `status`, `evidence` and `candidate`. Echo the job ID and input revision.
   Use `pass`, `fail` or `refused` with a verifiable reference. Only a passing
   repair supplies a non-null candidate. A passing review supplies the
   submitted review URL. Independent integration must verify that review,
   checks and protected merge before testing.
4. `turn.completed`, EOF and zero exit permit validation of the result.
   Errors, excess output, conflicting records and incomplete responses hold
   delivery. The wrapper retains stdout and stderr privately under the lease,
   with an 8 MB combined limit.

For the optional Codex profile use `"kind": "codex"`, supply only the
absolute executable in `argv`, and set `codex_home` to a verified private
credential directory. The wrapper runs the following argument pattern.

```text
codex exec --json --ephemeral --ignore-user-config --cd <checkout> --sandbox read-only --output-schema <schema> -
```

The Codex command skips the user configuration file, including connectors
configured there. The credential home and deployment sandbox still need
independent verification. For completed agent messages the Codex parser
ignores only explicit `commentary` before the single required `final_answer`.
A missing or unknown phase, a second final answer or an incomplete turn
leaves the job unresolved. A structured final refusal remains a refusal.

Repair uses `workspace-write`. If local policy prevents a commit, leave the
work held. Never relax the sandbox to complete a repair. The wrapper passes
instructions and job data through stdin. It correlates the CLI thread and
structured output. The CLI thread event does not attest the remote account,
so independent credential verification remains mandatory. The adapter
does not publish a review or a branch, enable spending, or deploy anything.
Only local CLI help and scripted events were tested. Actual CLI event
compatibility, account access and sandbox behavior require independent
verification before activation.
