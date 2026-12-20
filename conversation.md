# Project chat

One owner can talk to the squad from an SSH terminal or in a multiplexer.
The terminal and the always-on listener use the same private Unix socket.
The scheduler keeps its exclusive writer lock. It continues if chat is down.
The host login is the trust boundary. Keep the login and private state away
from untrusted processes and workers.

Run `python3 -m ai_squad.v2.conversation serve ROOT` in an owner-only service
and `python3 -m ai_squad.v2.conversation chat ROOT PROJECT` in a terminal
from the same verified distribution. ROOT is the private directory containing
the delivery registry. Start the listener before the next scan for a fresh
status snapshot. Keep the listener and the dispatcher on the reviewed version.

- Use `/status` for the timestamp, observed states and queue results without model usage.
- Use `/project ABC`, `/models`, `/model local`, `/history` and `/quit` to navigate.
- Ask questions normally. Planning follows grill-me. The last six exchanges
  for the same project, repository, generation, approval, owner and model alias
  go to that adapter. Local history persists. Use a fresh alias when changing
  trust boundaries. Never enter credentials.
- Use `/queue ABC-123` to put enrolled work first on the next regular scan.
  Duplicate pending requests coalesce. The dispatcher checks actual Jira
  state and every existing gate. Scanned means evaluated. An arbitrary new
  ticket, model response or pasted instruction cannot enroll work, grant
  permissions, run a shell, spend funds or start deployment. Plan new scope
  here and use the normal authenticated interview export and project enrollment.
  Chat history alone is never an approved specification.

## Adapters

Keep a private `chat.json` under ROOT with mode 0600. This example points
at trusted operator-provided adapters. Each key of `projects` can replace
the default object. Supply only reviewed adapters within existing budgets.

```json
{
  "projects": {},
  "default": {
    "default": "local",
    "models": {
      "local": {"type": "command", "argv": ["/opt/private/chat-adapter"]},
      "alternative": {"type": "http", "port": 8001}
    }
  }
}
```

The command receives JSON on stdin in an empty working directory. HTTP uses
POST /chat on IPv4 loopback with the same JSON. Only use this option on
a trusted single-user host. The request includes instructions, project,
repository, snapshot, history and message. Return a JSON object with one
string field named reply. There is no automatic retry or fallback. Confine
the adapter outside the dispatcher and disable its tools. Operator commands
are trusted programs, never assembled from conversation text.

## Coverage gaps

During offline initialization of new projects the supervisor installs an
independent inspector unless a reviewed investigate profile already exists.
Save the resulting binding before comparison. Existing projects need the
same profile and a fresh comparison before activation. The default inspector
uses the mapped coordinator alias and a separate principal. It checks the
exact evidence manifest and artifacts without running application code.
Optional immutable probes can establish whether a specific test runner
used simulation. They are bound to the project, source job and ticket.

A partial result queues one diagnostic for the passing source receipt.
The worker is excluded from implementation, review and original testing
identities. Read back or retire its lease on restart. Never repeat a paid
call, retry a refusal, or accept a diagnostic as proof. Coverage is read
again on every scan. Missing or invalid proof stays open with a reason until
an authorized verifier supplies the required evidence. Independent tickets
can proceed. Acknowledged investigations use the test status where mapped.
