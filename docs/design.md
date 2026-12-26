# Design

## The pass mark

A Jira ticket nobody has set up gets the label `squad-ready` and becomes a tested pull request into `stage`, with no settings changed.

`tests/test_engine.py`, class `PassMark`, is that sentence as a test. `tests/test_containers.py` repeats it with real containers and the real Claude Code program.

## How a ticket travels

```
labelled in Jira -> build -> test -> publish -> review -> merged or closed
                      ^________|                  (a person decides)
                   tests failed
```

1. **Pick up.** Once a minute the service searches Jira for the label. Then it reads the ticket itself, because Jira's search can lag, and reads the ticket's history to see who added the label.
2. **Build.** The agent gets a plain copy of the project and changes files.
3. **Test.** The service runs the project's own tests on exactly that change. If they fail, the output goes back to the agent, twice at most.
4. **Publish.** The service pushes one commit and opens one pull request.
5. **Report.** One Jira comment for each round, edited in place, says what changed, how to try it, what the tests said and what it cost.

## Decisions worth explaining

**Python, standard library only.** Ubuntu 24.04 already has Python 3.12, the earlier version was in Python too, and there is nothing to install or keep patched. Only Python 3.10 needs one small package, to read the settings file.

**The agent can't run anything.** Claude gets tools to read, search and edit files, and no shell or web. Ticket text comes from outside, so an agent that obeys a malicious ticket should have nothing to misuse. The price is that it can't run the tests while it works. The service runs them and sends the output back.

**Three containers, each trusted less.** Setup has a network but runs only code that is already on the base branch. The agent has a network and its own key, but no Jira or GitHub keys. The tests run the agent's code, with no network and no keys. A change that needs a new package therefore fails its tests, and a person has to add the package.

**"Could not check" is not "check failed".** `errors.Unavailable` means that we don't know. The service waits and looks again, and the ticket stays where it is. The earlier version mixed the two up and pulled finished tickets out of review.

**Labels, never statuses.** The service changes only `squad-` labels and its own comment, so it can't move a ticket out of anyone's review.

**Write down, look, then act.** Before a push or a pull request the service records what it is about to do. After a crash it looks for the result first. The tests kill the service at each of its writes and expect exactly one pull request.

**A claim that expires.** A worker owns a ticket for two minutes and keeps renewing. If it dies, the claim runs out and another worker continues. Every write names the claim, so a worker that was only slow can't overwrite its successor.

**Money is set aside first.** Each call is recorded with its cost limit before it starts. If the real cost never arrives, the limit counts as spent. A ticket's limit covers all its rounds, so adding the label again never resets it.

**A question stays with its answer.** Each round has its own comment, so a question isn't overwritten by the next report. The next round's prompt repeats the question, because an answer may only say "yes".

**The ticket says how hard the work is, the settings say which model that means.** Whoever writes the ticket knows the work best, so a label picks light, standard or heavy. The engine passes on only that word, so another provider can map it to its own models.

**Any provider.** `squad/agents/__init__.py` is the whole contract: a task goes in, and one of nine outcomes comes out. The engine never mentions Claude.

## When something goes wrong

| Problem | What happens |
| --- | --- |
| Usage limit | Uses the next provider, or waits until the reset time that Claude reports |
| Outage | Waits 5 minutes, then longer, up to an hour. Alerts after 5 failures |
| Expired sign-in or no credit | Alerts once, tries again every 15 minutes, and continues once the key works |
| Model refuses | Asks the next provider once, then a person, with the reason |
| Agent stuck or looping | Stops at the time or cost limit, or when the same change comes back twice |
| Crash or restart | Continues from the database, and removes the container it left behind |
| Something else stops a container | Not counted as a failed test. Waits and runs it again |
| Jira or GitHub unreachable | Waits 1, 2, 4 and up to 30 minutes. Alerts after 5 failures |
| Jira key that can only read | `squad check` finds it by sending empty writes to ticket number 0, which can't exist. During work, the log shows Jira's answer |
| Dead Jira key | Noticed by a sign-in check, because Jira's search answers a dead key with an empty list |
| The service crashes | systemd starts it again after 10 seconds, then more and more slowly, up to 10 minutes |
| The service itself stops | The hourly comment on the status ticket gets old. `squad health` fails, for a check on the same server |
| Little disk space | No work starts below `min_free_gb`, and an alert goes out. Three images per project are kept, work folders are removed after each step, and containers write no logs |
| A second copy is started | It refuses, because the first holds a lock on the data folder |
| Too many tickets at once | They wait in line. `usd_per_day` limits all of them together over 24 hours |

## What the official documentation says

Read on 24 December 2026.

- [Claude Code without a person](https://code.claude.com/docs/en/headless): `claude -p` with JSON output, tool limits and a cost limit. On a failed request `subtype` still says `success`, so the connector checks `is_error`.
- [Signing in on a server](https://code.claude.com/docs/en/authentication): `claude setup-token` makes a token that lasts a year and uses the plan's limits. A Console key is billed per use. The faster `--bare` mode doesn't accept the plan token, so it isn't used.
- [Plan limits](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan): `claude -p` on a plan counts toward the plan's limits.
- [Jira search](https://developer.atlassian.com/cloud/jira/platform/search-and-reconcile/): `/search` is gone, and `/search/jql` may lag behind recent changes.

- [systemd services](https://freedesktop.org/software/systemd/man/255/systemd.service.html): `RestartSteps` and `RestartMaxDelaySec` slow down restarts. With `KillMode=mixed` only the squad gets the stop signal, so Docker's client isn't cut off first.
- [Scoped Jira keys](https://support.atlassian.com/atlassian-account/docs/manage-api-tokens-for-your-atlassian-account/): they last a year at most.

## Also worth knowing

- The project's tests run on the base branch first. If they already fail there, no money is spent.
- Dependencies are installed from trusted code, and the tests then run without a network.
- A limit for all tickets together over 24 hours.
- Review by a second provider and merging to `stage` are not built yet. A person reviews and merges. When review comes, it gets a bot of its own, separate from the one that publishes.
