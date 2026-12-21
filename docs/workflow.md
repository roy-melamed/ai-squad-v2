# How AI Squad V2 works

Imagine two customers trying to book the last seat. The owner wants **one confirmed booking**, even if both requests arrive together. Does the squad need to write code? It starts by finding out.

This guide follows the [delivery supervisor](../delivery-service.md) with interviews, Jira epics, protected integration and evidence checks enabled. The booking story is illustrative. The [local pilot](../README.md#try-the-isolated-pilot) exercises a smaller, isolated version with fixtures.

[![From owner answers and Jira tasks through the scheduler, assessment, optional repair, review, integration, independent testing and evidence checks to one epic review.](workflow.svg)](workflow.svg)

[Planning](#1-plan-the-outcome) · [Scheduling](#2-decide-what-can-run) · [Delivery](#3-follow-one-ticket) · [Recovery](#4-recover-without-duplicating-work) · [Proof](#5-check-what-the-test-actually-proved) · [Epic review](#6-review-the-result-once) · [Try it](#try-it-locally)

## 1. Plan the outcome

**The owner decides what success looks like.** The agent checks the project first, then uses the [Grill Me interview](../skills/squad-it/workflow.md) to ask the remaining questions together with recommendations. In this example the owner chooses a single winner and a clear “sold out” response for the other customer.

The agent keeps the specification and acceptance criteria internally. A trusted adapter checks the original answers, the owner, the project and the interpretation. Open questions, a revoked answer or a changed brief prevent the new scope from proceeding. The owner does not need to approve the same requirements a second time in a document.

A project operator links the work under one Jira epic, maps the actual statuses and owners, and enrolls each task with its requirements, dependencies, limits and trusted verifiers. The operator must also verify the project configuration and obtain the [runtime authorization](../HANDOVER.md) for live use. A new Jira card alone cannot start a worker.

| Example epic · Book the last seat | What the verifier must establish | What the owner sees |
| --- | --- | --- |
| Booking API | Two simultaneous requests yield one booking and one conflict | Sanitized request and result |
| Checkout page | The second customer sees “Sold out” and cannot pay | Browser screenshot |
| Database constraint | Concurrent writes cannot allocate the seat twice | No separate demo |

### Where does Squad Home fit?

Squad Home is one way to put a conversational agent in a terminal such as Herdr. A host can provide that interface with its own harness and model. This repository ships a [project chat client and listener](../conversation.md) with command and HTTP adapters. An operator installs Squad Home separately. Both interfaces can use the same private scheduler inbox.

| Owner action | Effect |
| --- | --- |
| Ask for status | Read the last scheduled snapshot. Check its timestamp and errors. |
| Propose new work | Clarify and record a plan. The operator still needs to enroll the scope. |
| Enter `/queue ABC-123` in the bundled client | Prioritize an eligible, enrolled ticket on a regular scan. Duplicate pending requests coalesce. |

For example, after `/queue ABC-123`, the bundled client can report `ABC-123 · held` on `/status`. The dispatcher evaluated the ticket and found a blocker. Only a matching worker acknowledgment establishes activity. A verified result establishes what happened. The scheduler can keep working when the chat is closed.

**Why is the terminal quiet?** The dispatcher is a service. The [command worker](../command-worker.md) runs a short-lived process for one operation. There is no permanent developer or reviewer tab to watch. To trace a particular change, match the queue request (if there was one), worker receipt, PR commit, CI result, tested revision and Jira history.

## 2. Decide what can run

The [supervisor](../ai_squad/v2/delivery_service.py) holds the writer lock and shares worker capacity across projects. Each project keeps its own authenticated inputs, journal and holds. The [broker](../ai_squad/v2/broker.py) remembers where to resume when capacity runs out.

On each scan the [delivery engine](../ai_squad/v2/delivery.py) does four things.

1. **Read.** Load the current Jira snapshot and verify the project, permissions, issue identity and approved criteria. Read back outstanding reservations before selecting new work.
2. **Choose.** Consider priority requests first. Check dependencies, holds, previous results, independent identities and remaining capacity. One blocked task can wait while unrelated eligible tasks advance.
3. **Reserve.** Record the intended operation in the private journal. Check the current inputs and authority before acting. For worker operations, a verified session gets a lease for one operation. The scheduler requests retirement of the lease after the operation settles.
4. **Reconcile.** Verify the worker or service receipt, update Jira and read back the change. Publish a status snapshot. The next scan uses those facts to choose the next operation.

A receipt is a durable record tied to an operation, its input revision and the verified identity that performed it. The scheduler can reconstruct progress after a restart. It does not depend on a model remembering a conversation. The policy is deterministic given the same verified inputs. A model's proposed change can still vary.

The dispatcher selects a capability such as review or test. An adapter translates the assignment into a request for a particular tool. This lets a project replace a harness or model while keeping the same rules for identity, authorization, isolation and evidence. A new adapter must still pass those checks.

## 3. Follow one ticket

**The booking API already passes.** If assessment shows the current code satisfies the criterion, V2 checks the required proof for that revision. It can verify the task without a pull request.

**The booking API grants both requests.** With the corresponding adapters and permissions enabled, the change follows this route over multiple scans.

| Step | What allows the next step |
| --- | --- |
| Repair | A worker produces a bounded correction from the verified source. The publisher confirms the branch, commit and pull request. |
| Review | An independent reviewer examines the exact PR commit. A replacement commit needs fresh review. A configured project may also start with a [verified existing PR](../ai_squad/v2/existing.py). |
| Integrate | Current required checks, an independent approval, branch protections and the intended base and head must still match. The integration adapter verifies the resulting commit. |
| Test | A tester independent of the implementer and reviewer runs against that frozen commit. A newer branch tip cannot stand in for it. |
| Verify | The supervisor checks the receipt against every required observation. Only a complete, current result can verify the child. |

The [publication adapter](../publication.md), [review submission](../ai_squad/v2/reviewer.py) and [protected integration](../ai_squad/v2/stage.py) have separate responsibilities. A project can instead supply verified external integration evidence. Installing a worker grants no merge credentials. A different model name alone does not establish an independent reviewer.

Rejected work can return to repair within the configured limit. An eligible failed check can also lead to a bounded correction. Exhausting the limit opens an investigation. A failed protected build test requires reconciliation. A [separately authorized retest](../DELIVERY.md#retest-after-a-test-environment-failure) is limited to a corrected test environment and a side-effect-free test on the same build.

## 4. Recover without duplicating work

Suppose the reviewer finishes, but the network drops before the dispatcher sees the result. The journal still has the original reservation.

```mermaid
sequenceDiagram
    participant D as Dispatcher
    participant J as Project journal
    participant W as Worker adapter
    D->>J: Reserve review for commit A
    D->>W: Send review
    W->>W: Store the result
    W--xD: Reply lost
    Note over D,W: Next scan or restart
    D->>J: Read pending reservation
    D->>W: Look up review
    alt Matching result available
        W-->>D: Return receipt
        D->>J: Record verified result
    else Still uncertain
        D->>J: Keep the reservation pending
    end
```

The same principle applies to external writes. For example, a lost response to a Jira move calls for reading that issue again. Blind retries could create duplicate effects.

| Observation | Next behavior |
| --- | --- |
| Acknowledgment without completion | Check the original operation. A stall opens an investigation with an owner and deadline. A late verified result can still settle it. |
| Provider refusal | Preserve the refusal across scans and input changes. Keep dependent work on hold. |
| A required owner reply changed or conflicts with another answer | Stop the affected work until the decision is reconciled. |
| A service cannot confirm an attempted write | Preserve the reservation. Read back the remote state before considering any further effect. |

## 5. Check what the test actually proved

Consider a second example. An assistant passes its browser tests using a simulated model, but the ticket requires live inference and real embeddings.

1. The test receipt is valid for the checks it ran. The [coverage reader](../delivery-service.md#require-evidence-for-each-acceptance-criterion) detects the missing observations.
2. When configured, an [independent inspector](../ai_squad/v2/inspector.py) investigates once for that passing receipt. Its report explains the gap. The task stays open.
3. An authorized verifier must supply evidence tied to the same candidate and test. It may need a separate operator action or spending permission. The scheduler cannot manufacture proof or replay a one-use test.
4. A later scan rechecks the evidence. If every requirement now passes and the original inputs still match, the scheduler can verify the child without another chat message.

This distinction matters when tracing automation. The verifier can run outside the squad. A Jira transition proves that the scheduler processed the evidence only when the journal and Jira history corroborate it. It does not tell you who initiated the external test.

## 6. Review the result once

The [epic reconciler](../ai_squad/v2/epics.py) checks the configured children against actual Jira membership. A verified child can reach technical completion while siblings remain open. The [Jira adapter](../ai_squad/v2/epic_jira.py) checks the target status, ownership and parent and reads back each change.

For the booking example, the owner sees a browser capture of the sold-out state and one compact API example. Here is an illustrative response.

```text
POST /bookings {"seat":"A12"} → 409 {"reason":"sold_out"}
```

The private test record must also establish that exactly one request succeeded. One conflict response alone cannot prove that. The epic labels evidence as live, offline or simulated. Use non-sensitive data in the browser. The adapter verifies the screenshot bytes but cannot redact what is visible. Internal work still needs technical verification.

Once all children pass, the owner receives one review request for the exact set of revisions and results. A changed proof set invalidates the open request. Changed membership or missing evidence stops reconciliation. An entirely internal epic completes technically without asking for a review.

**Technical completion, owner acceptance and production release are separate decisions.** An epic in review is waiting for the owner. Neither a board move nor an accepted demo grants permission to spend, switch a live runtime or deploy.

## Try it locally

From the repository root on Linux with Python 3.10 or later, run these isolated tests. They use fixtures, local processes and Linux socket credentials. No Jira credentials, GitHub account or model key is needed.

```sh
PYTHONPATH=tests python3 -m unittest -v \
  test_conversation.Chat.test_socket_queue_dedup_bound_to_route_and_scope \
  test_epics.EpicTests.test_supervisor_review_test_epic_then_repeat_scan \
  test_investigate.Investigation.test_scan_diagnoses_once_then_only_trusted_evidence_completes \
  test_epics.EpicTests.test_real_board_preserves_tester_and_reconciles_lost_response
```

Look for four passing tests. They check [duplicate queue requests](../tests/test_conversation.py), [one review request across repeated scans](../tests/test_epics.py), [a missing observation that later arrives](../tests/test_investigate.py) and [a lost Jira response](../tests/test_epics.py). For the complete isolated suite, run `python3 verify.py`.

[Back to the README](../README.md) · [Engine contract](../DELIVERY.md) · [Live setup](../delivery-service.md) · [Worker isolation](../command-worker.md)
