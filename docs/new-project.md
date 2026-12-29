# From an idea to a project

This is for the assistant that a person talks to, before the squad gets any work. The person has the idea and makes the decisions. The assistant does the rest.

It holds for any assistant, whatever model or program it runs on. Keep rules like these in `AGENTS.md` and in this repository, and let files that only one program reads point there. Rules kept in one program's own files get lost when it is replaced, and that has happened here.

## 1. Ask until nothing is assumed

Use the [grill-me](https://github.com/mattpocock/skills/tree/main/skills/productivity/grill-me) interview for every new project, and for every new piece of work that needs a design, requirements or a specification. A small fix whose result is already clear needs no interview.

- Look up facts yourself. Ask only for decisions, all that can be answered now in one round, each with your own recommendation.
- Reuse answers that were already given.
- Go on until every decision that would change the result is made.

## 2. Disagree when you have a reason

Agreeing to please somebody costs them more than an argument does. Doubt what the person says as well as your own first idea, and check both against the code, the board and the documentation.

- Say plainly when something is wrong, unneeded or too expensive, with the reason and what you would do.
- Say as plainly when the person is right and you were not. Don't invent objections either.
- The person decides. After that, do it their way and note the reason.

## 3. Write the specification, and don't ask anybody to read it

The answers become `specs/<epic>.md` in the project's own repository: what must be true, what is left out, the decisions with their reasons, and how each result can be shown. The person approved it by answering, so it is never sent to them for approval. Agents that build and review read it with the rest of the project, and each ticket names it and repeats what must be true for that ticket.

When a decision changes later, change the specification first and then the tickets.

Once the interview is over, work starts without another question. End it with a few lines on what was understood, so that the person can object.

## 4. Two branches

- `stage` is where finished tickets come together. It does what other teams use `dev` for.
- `main` is what is approved. An approval of an epic in Jira takes the work there and to production, without another step. A single ticket goes there by itself.

Every ticket is tested and reviewed on its own branch, before it reaches `stage`. The finished epic is then tried from `stage`. A third branch between them would hold the same commits, because the squad works on one ticket at a time, and it would add one more merge that can go wrong.

Add one when that stops being true: when several people or squads work at the same time, or when testers need a running copy that must not change while the next tickets are merged.

What this can't do: work from an epic that the person turns down is already in `stage`. It is corrected there by another round. Until then the squad keeps it out of `main`, and also what was built on top of it.

## 5. The Jira project

Only statuses that are used. Each needs the right category, because Jira's reports and the crossed-out tickets go by that and not by the name:

| Status | Category | Meaning |
| --- | --- | --- |
| To Do | To Do | Not started |
| In Progress | In Progress | An agent builds it |
| Code Review | In Progress | Tests, review and trying the result |
| Evidence Review | In Progress | The person decides |
| Approved | In Progress | The person said yes, and the squad finishes it |
| Done | Done | Finished |
| Won't Do | Done | Nobody works on it any more |

`python3 -m squad check` names a missing status and a wrong category. Run it before the first ticket.

## 6. The repository and the settings

- Create `main` and `stage`, protect both, and give both of the squad's GitHub apps access. Let the publishing app merge into `main` through pull requests.
- Start with what the tests and the app need to run. Tests have no network, so every package must be installed by `setup` from what is already on `stage`.
- Add the project's section to the settings, with `agent_review` and a `demo` that starts everything a person or a program can use.
- Decide in the interview where production is, who can reach it and what it costs. Then set `release` and `deploy`.
- Keep the first epic small, but complete from the first screen or call to the stored data. It shows early whether the setup is right.
