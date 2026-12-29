# AI Squad V2

Assign a Jira epic to the squad, and approve the finished result.

![You assign an epic or a ticket in Jira. For each ticket an agent builds the change, the squad runs the tests in a sealed container, and a second agent run reviews it. Mistakes go back to the builder. The squad merges into stage, tries the result in a real browser, and you approve it with the evidence. Then it goes to main by itself.](docs/how-it-works.svg)

A small service watches Jira. When someone on your list assigns work to the squad's account, a coding agent writes each change, the service runs the project's own tests, another run of an agent reviews the pull request, and the squad merges it into `stage`. Then it tries the finished work, in a real browser or with real API calls. If that has something to show, you get the pictures or the calls with their answers, what you can do now and what is limited, and you decide. If not, it finishes by itself. With `release` on, your approval is the last step: the squad merges exactly what it tried into `main` and runs your deployment.

The tickets move on the board by themselves, and a comment on each says how it went and what it cost. Nothing is set up per ticket.

You choose how much the squad may do. Without the settings `agent_review` and `[projects.KEY.demo]`, it stops at a tested pull request that waits for your review.

[How it works, and why](docs/design.md) · [From an idea to a project](docs/new-project.md) · [Try it without any account](#try-it-without-any-account) · [What you do on the board](#on-the-board)

## Why it tries the work itself

A new page once passed its tests and its review, and its ticket was closed. The demo that people open still ran the old version, and nobody had looked. Passing tests say that the code does what the tests ask. They don't say that a person gets what they asked for. So now nothing that can be seen, or that changes what an API call returns, counts as finished until the squad has used it and a person has seen the evidence.

These projects are built with it: [Backstage](https://github.com/roy-melamed/backstage-festival-assistant/tree/stage#readme), a festival assistant, and [URL Shortener](https://github.com/roy-melamed/url-shortener-api/tree/stage#readme), which the [first squad](https://github.com/roy-melamed/ai-squad) began.

## Try it without any account

Needs Linux with git 2.38 and Python 3.10, or newer (3.10 also needs the package `tomli`). With Docker it also runs the real containers and the real Claude Code program. Jira, GitHub and the model are stand-ins, so it costs nothing.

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
| `squad/board.py` | What people hand over and approve in Jira, epics, and where tickets go on the board |
| `squad/store.py` | The database: tickets, claims, runs and their cost |
| `squad/agents/` | The contract for any coding agent, and the Claude connector |
| `squad/sandbox.py` | The containers |
| `squad/release.py` | From approved to `main` and to production |
| `squad/tour.py` | The browser that tries finished work and takes the pictures |
| `squad/feed.py`, `squad/watch.py` | The live feed of what the agents do, and the view of it |
| `squad/repo.py` | Git, kept away from the agent |
| `squad/jira.py`, `squad/github.py` | The two services it talks to |
| `squad/report.py` | The words people read, and the prompt |

## Run it

1. Copy `squad.example.toml` to `/etc/squad/squad.toml` and fill it in.
2. Put each key in the file it names, readable only by the service's user.
3. Build the agent's image: `docker build -t squad-claude -f ops/claude.Dockerfile ops`
   For projects with a page to look at, build the browser too: `docker build -t squad-browser -f ops/browser.Dockerfile ops`
4. Try every connection: `python3 -m squad check --config /etc/squad/squad.toml`. It changes nothing. `UNSURE` marks what it couldn't prove or a status your board doesn't have, and the agent's key is only looked at, not tried. The last line names the tickets that would start
5. Do one round and stop: `python3 -m squad once --config /etc/squad/squad.toml`
6. Keep it running: `ops/install-service.sh squad /etc/squad/squad.toml`, run by the squad's own user, writes a systemd service and leaves it switched off. `sudo systemctl enable --now squad` starts it, now and after every reboot. This needs systemd 254 or newer, as in Ubuntu 24.04.

Give it a `status_ticket` in the settings, a Jira ticket that you watch. Alerts arrive there as new comments, so Jira mails you. One more comment there is renewed every hour. If it is more than two hours old, the squad has stopped or can't reach Jira.

Stopping is safe at any moment, also in the middle of a ticket or an epic. After the start everything continues by itself. Only the agent or the tests that were at work begin their step again, so a moment with no agent at work is the cheapest one: `docker ps --filter name=-agent-` shows them. On a normal stop or reboot Claude says what it has spent so far, and that counts. After a crash or a power cut nobody knows, so that run counts with its full cost limit.

`python3 -m squad status` lists the tickets. `python3 -m squad health` fails when the service has gone quiet, so run it from somewhere outside the service.

`python3 -m squad watch --config /etc/squad/squad.toml` shows the agents at work, live: which ticket, builder or reviewer, the files they read and edit, and what they say. Run it as the service's user, in any terminal, as often as you like. You can only watch. Closing it changes nothing, and the squad doesn't notice whether anybody looks.

The service's user needs access to Docker, which on most servers is as powerful as root. Give it an account of its own.

Only one process works with a `data` folder at a time, and a second one refuses to start. Several squads can share a server if each has its own `data` folder and its own Jira projects. Containers and images are named after that folder, so stop the service before you move it.

## On the board

You move and assign tickets, and need no label. "The squad" below is its Jira account.

| You do | Then the squad |
| --- | --- |
| Assign a ticket in To Do to the squad | Moves it to In Progress, and starts once the ticket was left alone for two minutes |
| Assign an epic in To Do to the squad | Works through the epic's tickets in To Do, oldest first, on one branch |
| Answer its question in a comment, and assign the ticket back | Starts another round with your answer |
| Move finished work to Approved, and assign it to the squad | Merges it into `stage` and moves it to Done, if `merge_on_approval` is on |
| Write in a comment what to change, and assign it to the squad | Changes the same pull request |
| Move an epic, or a ticket labelled `squad-ask`, from Evidence Review to Approved | Finishes it. This needs `agent_review` |
| Merge or close the pull request on GitHub | Moves the ticket to Done, or back to To Do |

When the squad needs you, it assigns the ticket to you: with a question, or in Evidence Review with a pull request. The tickets of an epic wait in Code Review, and only the epic comes to you.

Only people on the `allowed` list count, by the ticket's history in Jira. A ticket that somebody else assigned doesn't start, and the squad's own account can't approve anything.

If you move a ticket by hand while the squad works on it, it stays where you put it until the next round or the merge. The squad looks for a status by its usual names, such as In Review where there is no Evidence Review. Boards with other names set them under `[projects.KEY.statuses]`. A missing status or a move that Jira refuses never stops the work.

With `agent_review` on, you only approve epics, and single tickets that you labelled `squad-ask`. An agent reviews each pull request with a GitHub App of its own, and the squad merges it into `stage`. When all tickets of an epic are merged, the epic comes to you in Evidence Review, unless the project has a demo and there is neither a picture nor an API call to show. Boards of team-managed Jira projects don't show epics as cards, so there open it by its link or from the list. Move it to Approved to finish it, or write a comment and assign it to the squad. A ticket without an epic goes straight to Done. The second app needs the rights to write pull requests and contents, because GitHub counts only reviews from accounts that can write. The squad uses it for reviews and nothing else. Its settings go under `[reviewer]`.

### Approved means released

`release = "main"` in a project with `agent_review` takes finished work the rest of the way. `deploy` is a command of your own that brings it to production.

- Your approval in Jira starts it. Work that finishes by itself, like a single ticket, is released by itself too.
- The squad opens a pull request into `main` with exactly the commit it tried, waits for GitHub's checks and merges it. `main` must hold nothing that `stage` lacks.
- Work that isn't approved never goes along. If an approved epic builds on one that still waits for you, it waits too, and its comment names the other one.
- `deploy` runs on the server itself, with the new commit of `main` in `SQUAD_COMMIT`. If it fails you get an alert, and the squad tries again every hour. Without `deploy`, the comment says that nothing was deployed.
- The comment on the ticket always says where the work is. After a deployment that worked, the ticket moves to Deployed to Production, if the board has that.

If `main` is protected, allow the publishing app to merge there through pull requests. Keep the required checks in a rule that has no exception for it, because GitHub alone decides whether they have passed. A change to `.github/workflows` needs a person, because the app has no right to workflows.

### Finished work is tried first

With a `[projects.KEY.demo]` section, nothing counts as finished before the squad has tried it. After the merge it starts the app in a closed container. An agent plans the steps from the ticket. The squad takes them, in a real browser that makes pictures or with real API calls, and records what happens. Then an agent looks at that the way a person would.

- An epic that can be seen comes to you in Evidence Review. `visible` says which files that means. The comment shows the pictures, with a few sentences on what you can do now and what is limited. Tests and reviews are in the pull requests.
- An epic that changes what an API call returns comes to you as well. The comment shows up to three real calls and their answers, cut short. The squad makes them on the merged work, so an agent can't make up an answer. `api` says which files can change an answer. Without it, that's every file. For those the agent decides whether there is a call to show.
- Calls reach only what `start` starts. If the page and the API are separate programs, start both.
- A ticket without an epic is tried in the same way, but goes to Done by itself when the result is right. The pictures and calls stay in its comment. For a big single ticket that you want to approve, add the label `squad-ask` before you hand it over.
- Work with neither a picture nor an API call to show, an epic too, goes to Done once the demo has opened. There is nothing to look at, so nobody is asked.
- If the app doesn't start, a step keeps failing or the pictures or answers are wrong, the ticket is stopped with the reason. Write a comment and assign it back for a repair, or assign it back without one to only try again.
- `update` is a command of your own that brings the demo people open up to date. It runs on the server itself with the merged commit in `SQUAD_COMMIT`, so don't let it run files from the project outside a container. Its last line goes into the report, and so does a failure.

Without `agent_review`, `merge_on_approval` decides. It is off at first. When it is on, the squad merges only the commit it tested, only into the project's `base`, and only when GitHub calls the pull request clean. Otherwise the ticket comes back to you with the reason. Without it, or without a status called Approved, you approve by merging the pull request.

A new round has a comment of its own, so a question stays on the ticket. The cost and time limits for one ticket count all its rounds.

The labels `squad-working`, `squad-review`, `squad-blocked` and `squad-done` are the squad's own and only for searching. Adding `squad-ready` still starts a ticket at once, from any status.

Two labels of your own can choose how strong a model a ticket gets. Add one before you hand the ticket over:

| Label | For |
| --- | --- |
| `squad-light` | Small, clear changes. If the tests fail, the next try gets the standard model |
| `squad-heavy` | Hard or wide changes |

Without either, the ticket gets the standard model. The settings say which models these are. A third label, `squad-ask`, brings a single ticket to you for approval, as if it were an epic.

## Add another provider

Write one class with a `run` method that returns a `Result`, and add it to `connect()` in `squad/agents/__init__.py`. `tests/fakes.py` has a 15-line example. The live view then shows when its runs start and how they end. To show the steps in between too, pass its output to `task.live`, as `squad/agents/claude.py` does.

## The earlier version

This is a full rewrite. The earlier code needed every ticket set up by hand, so it was replaced and stays in the git history, up to commit `c39011a`. Its safety rules live on here: record an action before doing it, look before repeating it, and give agents no Jira or GitHub keys.

## Not there yet

- Review by a second provider. The reviewing agent uses the same one as the builder so far.
- Splitting an epic into tickets. An epic without tickets is worked on as one piece.
- Solving a conflict with newer work on `stage`. The ticket comes back to you instead.
- Projects whose tests need a database or another service beside them.
- Changes that need a new package.
