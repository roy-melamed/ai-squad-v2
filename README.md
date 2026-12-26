# AI Squad V2

Add a label to a Jira ticket and get a tested pull request.

A small service watches Jira. When someone on your list adds the label `squad-ready`, a coding agent writes the change, the service runs the project's own tests in a sealed container, and a pull request opens for you to review. A Jira comment shows how it went. Nothing is set up per ticket.

[How it works, and why](docs/design.md)

## Try it without any account

Needs Linux with git and Python 3.10 or newer (3.10 also needs the package `tomli`). With Docker it also runs the real containers and the real Claude Code program. Jira, GitHub and the model are stand-ins, so it costs nothing.

```sh
docker build -t squad-claude -f ops/claude.Dockerfile ops   # optional
docker pull python:3.12-slim                                # optional
tests/run.sh
```

## Read the code

Start with `engine.py`. It holds the whole flow and every decision about failures.

| File | What it does |
| --- | --- |
| `squad/engine.py` | What happens to a ticket, step by step, and when something fails |
| `squad/store.py` | The database: tickets, claims, runs and their cost |
| `squad/agents/` | The contract for any coding agent, and the Claude connector |
| `squad/sandbox.py` | The containers |
| `squad/repo.py` | Git, kept away from the agent |
| `squad/jira.py`, `squad/github.py` | The two services it talks to |
| `squad/report.py` | The words people read, and the prompt |

## Run it

1. Copy `squad.example.toml` to `/etc/squad/squad.toml` and fill it in.
2. Put each key in the file it names, readable only by the service's user.
3. Build the agent's image: `docker build -t squad-claude -f ops/claude.Dockerfile ops`
4. Try every connection: `python3 -m squad check --config /etc/squad/squad.toml`. It changes nothing. `UNSURE` marks what it couldn't prove, and the agent's key is only looked at, not tried
5. Do one round and stop: `python3 -m squad once --config /etc/squad/squad.toml`
6. Keep it running: `ops/install-service.sh squad /etc/squad/squad.toml`, run by the squad's own user, writes a systemd service and leaves it switched off. `sudo systemctl enable --now squad` starts it, now and after every reboot. This needs systemd 254 or newer, as in Ubuntu 24.04.

Give it a `status_ticket` in the settings, a Jira ticket that you watch. Alerts arrive there as new comments, so Jira mails you. One more comment there is renewed every hour. If it is more than two hours old, the squad has stopped or can't reach Jira.

Stopping is safe at any moment, and the ticket continues later. A Claude run that is cut off counts with its full cost limit, because its real cost is unknown. So stop when the status comment says that nothing is in work, if you can.

`python3 -m squad status` lists the tickets. `python3 -m squad health` fails when the service has gone quiet, so run it from somewhere outside the service.

The service's user needs access to Docker, which on most servers is as powerful as root. Give it an account of its own.

Only one process works with a `data` folder at a time, and a second one refuses to start. Several squads can share a server if each has its own `data` folder and its own Jira projects. Containers and images are named after that folder, so stop the service before you move it.

## Labels

| Label | Meaning |
| --- | --- |
| `squad-ready` | You add it. Work may start |
| `squad-working` | The squad has the ticket |
| `squad-review` | A pull request waits for you |
| `squad-blocked` | It needs you. The comment says why |
| `squad-done` | You merged the pull request |

Two more labels choose how strong a model the ticket gets. Add one before `squad-ready`:

| Label | For |
| --- | --- |
| `squad-light` | Small, clear changes. If the tests fail, the next try gets the standard model |
| `squad-heavy` | Hard or wide changes |

Without either, the ticket gets the standard model. The settings say which models these are.

To continue a blocked ticket, answer in a comment or edit the ticket, then add `squad-ready` again. That starts a new round from the current `stage`, with a comment of its own, so the question stays on the ticket. The next round gets the question together with your answer. The cost and time limits for one ticket count all its rounds. Adding it while the squad is working also asks for another round, after this one.

## Add another provider

Write one class with a `run` method that returns a `Result`, and add it to `connect()` in `squad/agents/__init__.py`. `tests/fakes.py` has a 15-line example.

## The earlier version

This is a full rewrite. The earlier code needed every ticket set up by hand, so it was replaced and stays in the git history, up to commit `c39011a`. Its safety rules live on here: record an action before doing it, look before repeating it, and give agents no Jira or GitHub keys.

## Not there yet

- Review by a second model, and merging to `stage`.
- Projects whose tests need a database or another service beside them.
- Changes that need a new package.
