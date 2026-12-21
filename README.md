# AI Squad V2

What should happen when two customers try to book the last seat? The owner decides the outcome. AI Squad V2 turns that decision into checks, coordinates the work across projects and brings the result back to the owner on one Jira epic.

- **Specification-driven development (SDD)** sets the test before anyone edits code. The same criteria guide the initial assessment, any repair and the final verification.
- **Human in the loop (HITL)** gives the owner the product decisions. The squad asks about unresolved choices, handles technical failures and shows the owner the combined result for acceptance.

**[Follow one decision from conversation to evidence](docs/workflow.md)** · [Full-size diagram](docs/workflow.svg) · [Run six workflow tests](docs/workflow.md#try-it-locally)

[![The owner defines the outcome. The squad turns it into testable criteria, checks the current build, repairs defects and verifies each task. The owner reviews the combined result once on the Jira epic.](docs/workflow.svg)](docs/workflow.md)

The diagram shows the opt-in [delivery supervisor](delivery-service.md) with protected integration and Jira epics enabled. Purple marks owner decisions. Blue shows where the squad defines and checks the specification. [Planning and epic review](skills/squad-it/workflow.md) · [Supervisor setup](delivery-service.md#interviews-and-epics)

## Try the isolated pilot

What should an AI system do when the software already meets the specification? Try the last-seat experiment. Two customers request the last reservation at the same instant. One implementation grants it twice. The other needs no change.

The **isolated pilot** runs separately from the [opt-in delivery supervisor](delivery-service.md). The scheduler, SQLite journals, concurrent booking requests and lost-response recovery run locally. The approvals, Jira service, model replies, integration checks and worker identities are fixtures. The examples require no credentials. The package uses the Python standard library and POSIX file locks. Use Python 3.10 or later on Linux for the full suite, which checks Linux socket credentials.

### Compare the workflows

From the repository root, run the following commands.

```sh
python3 -m ai_squad v2 pilot
python3 verify.py
```

The `v2 pilot` command measures only the matched booking benchmark. Use `python3 verify.py` for the overall isolated pilot verdict. It requires the benchmark, full suite and named gates for restart, alerts, stalls, adapter swaps, rollback, protected integration, disposable worker recovery and tracker readback. CI runs the same verifier. Fixture results measure protocol behavior and recovery in isolation.

The benchmark compares the original Board queue with V2 on the same two inputs. Both receive a worker that saves its result and loses the first reply. A simulated operator recovers the original Board claim. V2 reads back the durable result when the scheduler returns. The baseline is the Board API, which is narrower than a complete installation with extra recovery scripts. Time and disk use vary. Inspect `pairs` for raw actions, evidence and decision counts. The test fails on missed defects, budget overruns or failure to reduce manual recovery.

Tests use temporary directories, child processes and loopback HTTP servers. The two recorded model protocols exercise parsing and refusal handling without paid inference. Installed clients use the command `ai-squad-v2` in an isolated environment. Avoid installing both generations into one environment because they share a Python import name.

## Try one scheduler with two projects

```sh
demo=$(mktemp -d)
python3 -m ai_squad --root "$demo/a" v2 init --project alpha
python3 -m ai_squad --root "$demo/b" v2 init --project beta --correct
python3 -m ai_squad --root "$demo" v2 serve \
  --config "$demo/a/.squad-v2/config.json" \
  --config "$demo/b/.squad-v2/config.json" --cycles 6 --interval 1
python3 -m ai_squad --root "$demo/a" v2 board
python3 -m ai_squad --root "$demo/a" v2 evidence --outcome seat
```

Each project has its own specification, tracker and ledger. Both use the same outcome ID. The scheduler admits one project with sends per cycle, remembers where to resume and skips past blocked projects. Use one shared scheduler root. A stopped scheduler can be observed independently with `v2 watch --max-age 60` on the project root.

Use `v2 scan` to run one additional cycle. Copy a scan ID into `v2 replay --scan ID` to recompute its selection without calling a model or sending any work. Use `v2 lesson --id ID` to inspect a failed experiment. For a simulated decision, use the exact revision and question ID on the current card.

```sh
python3 -m ai_squad --root "$demo/a" v2 reply --outcome seat \
  --decision accept --revision REVISION --question QUESTION_ID
python3 -m ai_squad --root "$demo/a" v2 scan
```

The example records a synthetic owner decision for the booking case. It gives no authority over any real project.

## Boundaries

- [Working agreement](AGENTS.md) and [workflow skill](skills/squad-it/SKILL.md) define the portable rules.
- [Core](ai_squad/v2/core.py) ranks recorded proposals, reserves before delivery and stores replay inputs. [Broker](ai_squad/v2/broker.py) serializes cycles. [Tracker](ai_squad/v2/jira.py) has an injectable serialized service and local fixtures. [Workers](ai_squad/v2/workers.py) support subprocess packets and an injected session client. The example uses a deterministic recorded planner and a local booking harness.
- [Learning](ai_squad/v2/learning.py) archives referenced lessons, evaluates policy changes and supports recovery of disposable scratch entries. Its archive is local. It never deletes working files.
- [Baseline](ai_squad/_baseline/) is the frozen Board comparison from AI Squad revision `89b8fc8ff4ddbdb6405c784181095ff5c7f04e48`. It has no scheduled service. Its role definitions exist only for the measurement.
- `python3 -m ai_squad v2 inventory PATH_TO_QUEUE [OTHER_QUEUE]` reports checkpoints and pending work from old dispatcher ledgers in read-only mode. Keep these reports private. They do not cover out-of-band holds or prove migration readiness.

## Opt-in delivery and live handover

The delivery engine routes approved outcomes by capability and capacity. It can
use disposable workers for assessment, bounded repair, exact independent
review and frozen testing after verified protected integration. Acknowledged
work and verified evidence drive tracker projection. Stalls and uncertain
effects remain in recovery. The engine verifies submitted integration evidence
through its adapter. Merge, promotion, spending and deployment each retain
their own authorization.

The [engine guide](DELIVERY.md) defines the project- and harness-independent
contract. The [delivery supervisor guide](delivery-service.md) covers the private
registry and opt-in service. The [command worker guide](command-worker.md)
describes the Linux adapter, including the need for external sandboxing,
credential isolation and verified native accounts.

Follow the [handover procedure](HANDOVER.md) before live use. Match live inputs
read-only, preserve earlier receipts, decisions and holds, verify operational
limits, and independently review and test the frozen delivery release. Each project needs activation authority. An owner can opt into
[reviewed maintenance](maintenance.md) once to automate routine switches.
Human acceptance binds the tested epic revision set. Inhibit the old writer before
starting its replacement. On rollback, fence the new writer and reconcile
outstanding effects before restoring the previous one.

See [terminal chat, model adapters and missing evidence](conversation.md).
