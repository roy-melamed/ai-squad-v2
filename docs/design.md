# Design

## The pass mark

A Jira ticket nobody has set up is assigned to the squad and becomes a tested pull request into `stage`, with no settings changed.

![The whole way of an epic, with an agent as reviewer and a demo](how-it-works.svg)

`tests/test_engine.py`, class `PassMark`, is that sentence as a test. `tests/test_containers.py` repeats it with real containers and the real Claude Code program.

## How a ticket travels

```
handed over in Jira -> build -> test -> publish -> review -> merged or closed
                         ^________|                  (a person decides)
                      tests failed
```

1. **Pick up.** Once a minute the service searches Jira for tickets assigned to its account. Then it reads the ticket itself, because Jira's search can lag, and reads the ticket's history to see who assigned it.
2. **Build.** The agent gets a plain copy of the project and changes files.
3. **Test.** The service runs the project's own tests on exactly that change. If they fail, the output goes back to the agent, twice at most.
4. **Publish.** The service pushes one commit and opens one pull request.
5. **Report.** One Jira comment for each round, edited in place, says what changed, how to try it, what the tests said and what it cost. The ticket moves to review and is assigned to the person who handed it over.

With `agent_review` on, an agent decides about each ticket and a person only about epics:

```
... -> publish -> check -> merging -> merged, or for an epic: Evidence Review -> approved
          build <-- changes   |                               (a person decides)
           test <-- update <--- newer work reached stage first
```

1. **Check.** Another run of an agent, with read-only tools, gets the ticket and the change. A bot of its own approves the pull request or asks for changes. Changes go back to the builder, twice at most, and then a person is asked.
2. **Merge.** The publishing bot merges exactly the approved commit once GitHub allows it. If newer work reached `stage` first, the squad takes that in, and tests and reviews the result again.
3. **Show.** In a project with a demo, the merged work is started and tried, in a real browser or with API calls. An agent writes the steps, and the service takes them, makes the pictures and calls, and records the answers. The agent has no hand in what is recorded. Another run then compares that with what was asked for.
4. **Evidence.** When all tickets of an epic are merged, the epic moves to Evidence Review with the pictures or API calls, what a person can do now, what is limited, and links to the pull requests. A person moves it to Approved. With `release` on, that takes it to `main` and to production. In a project with a demo, an epic with neither to show is finished without asking. So is a ticket without an epic, unless it has the label `squad-ask`.

## Decisions worth explaining

**No evidence, no question.** Asking a person to approve something they can't look at only teaches them to click. So a person is asked when there are pictures, or API calls with their answers, and the comment starts with them. Which files can matter is a setting. Whether a change to them has a call to show is an agent's judgement, and it is told to try when in doubt. How the work was tested and reviewed is one click away in the pull request.

**Small work asks nobody.** The squad once asked about every single ticket with a picture. Repairs and tests came one after the other, and the person approved each without a second thought, which is no check at all. So a person decides about epics. A single ticket is tried just as strictly, and stops if the result is wrong, but a right result is finished and released without them. The label `squad-ask` is for the rare single ticket that is big. An agent doesn't judge what is big, because it would be deciding when it needs watching.

**An approval is the release.** Approved work once waited on `stage` for somebody to merge it to `main`, and nobody did. A person decides once, when they look at the evidence, so a second step only adds a place to forget. The release is a pull request with the commit that was tried, so what goes out is what was approved, and the rules of `main` still count. A release never holds work that waits for approval or was turned down: the squad remembers every commit it merged into `stage` and for which ticket. One stubborn epic can therefore hold back newer ones. That is the price of one shared `stage`, and the comment names it.

**Two branches, no `dev`.** Tickets are tested and reviewed before they reach `stage`, and one squad works on one ticket at a time. A `dev` branch below it would hold the same commits. [From an idea to a project](new-project.md) says when that changes, and what it can't do.

**The questions are the approval.** A person answers an interview before the work, and approves the result after it. The specification in between is for the agents. A person who has to read it only repeats the answers they gave.

**Nothing that has something to show counts before it was tried.** Tests and a review can both pass while the page is not what somebody asked for, or while the running demo is still the old one. So the squad uses the merged work first. The service, and not an agent, takes the steps and the pictures and makes the calls, so an agent can't claim a result that didn't happen. The comment shows a call as it was sent and answered, without any words of the agent's in it. If the squad can't tell which files changed, it treats the work as something to show.

**Python, standard library only.** Ubuntu 24.04 already has Python 3.12, the earlier version was in Python too, and there is nothing to install or keep patched. Only Python 3.10 needs one small package, to read the settings file.

**The agent can't run anything.** Claude gets tools to read, search and edit files, and no shell or web. Ticket text comes from outside, so an agent that obeys a malicious ticket should have nothing to misuse. The price is that it can't run the tests while it works. The service runs them and sends the output back.

**Three containers, each trusted less.** Setup has a network but runs only code that is already on the base branch. The agent has a network and its own key, but no Jira or GitHub keys. The tests run the agent's code, with no network and no keys. A change that needs a new package therefore fails its tests, and a person has to add the package.

**"Could not check" is not "check failed".** `errors.Unavailable` means that we don't know. The service waits and looks again, and the ticket stays where it is. The earlier version mixed the two up and pulled finished tickets out of review.

**The board is the whole conversation.** People assign, move and comment, as they would with a colleague. The status says how far a ticket is, and the person on it says whose turn it is. The first version of this service changed only labels, to stay out of people's way, but then nothing moved on the board and people had to know the labels.

**The squad moves a ticket only from where it put it.** It remembers the status it last set. If the ticket is somewhere else, a person moved it, and it stays there. A new round may move it from anywhere, because a person asked for that, and so may a merge, because that is a fact.

**An approval is two changes by one person on the list, after the review began.** The status went to Approved and the ticket went to the squad. The service checks both in the ticket's history. When it gives a ticket to someone it first records the newest change it knows, so an older approval never counts and an answer that arrives during a crash isn't lost.

**Merging is off until someone turns it on.** Then an approval merges exactly the tested commit, into `base` only. GitHub gets the commit with the request and refuses if the pull request holds another one.

**With `agent_review`, a person approves results and not pull requests.** The rule on `stage` still asks for a review, and the reviewing bot gives it. GitHub counts only reviews from accounts that can write, so that bot has the right to, but the squad uses it for reviews and nothing else. The publishing bot can't approve its own work, and neither key ever reaches an agent. The builder and the reviewer may be the same model, so the review is a second look and not a guarantee. The reviewer isn't shown what the builder says about its own work. Any answer but a clear approval counts as an objection. Finish the epics in work before switching it on, because they were begun as one pull request.

**An epic's approval is one move.** Someone on the list moves it to Approved, and the ticket's history shows who did. Nobody has to assign it. The squad's own account can't approve.

**Without `agent_review`, an epic is one branch and one pull request.** Its tickets are built one after the other, each on top of the last, because later tickets usually need the earlier ones. A person reviews the result once. A ticket that stops with a question holds the ones after it. Setup still runs on the base branch alone, so no agent's work ever runs with a network.

**Two quiet minutes first.** A ticket can be assigned before its text is finished, or a moment before it is moved to Approved. So a ticket has to be left alone for two minutes before a round starts. An approval needs no wait.

**Write down, look, then act.** Before a push or a pull request the service records what it is about to do. After a crash it looks for the result first. The tests kill the service at each of its writes and expect exactly one pull request.

**A claim that expires.** A worker owns a ticket for two minutes and keeps renewing. If it dies, the claim runs out and another worker continues. Every write names the claim, so a worker that was only slow can't overwrite its successor.

**Money is set aside first.** Each call is recorded with its cost limit before it starts. If the real cost never arrives, the limit counts as spent. A ticket's limit covers all its rounds, so handing it over again never resets it.

**A stop asks first.** When the service stops, it tells the agent to end by itself, and removes the container after ten seconds at most. Claude then still reports its cost. That report leaves out the answer it was writing at that moment, so a bit more is counted, never less. Otherwise a few updates of the squad on one afternoon would use up the limits of the ticket in work, although hardly anything was spent, and the ticket would wait for a person. A crash gives no such report, so there the whole limit counts, and after three in one round a person is asked, because the ticket may be the cause.

**A question stays with its answer.** Each round has its own comment, so a question isn't overwritten by the next report. The next round's prompt repeats the question, because an answer may only say "yes".

**The ticket says how hard the work is, the settings say which model that means.** Whoever writes the ticket knows the work best, so a label picks light, standard or heavy. The engine passes on only that word, so another provider can map it to its own models.

**Any provider.** `squad/agents/__init__.py` is the whole contract: a task goes in, and one of nine outcomes comes out. The engine never mentions Claude.

**Watching never gets in the way.** Each agent's output also goes to a feed, two files of at most 2 MB in the data folder that only the service's user can read. It is handed over without waiting, and a thread of its own writes it. So if the disk is full or hangs, or nobody understands the output, entries are missing from the feed and the run goes on. The end of a run waits for it two seconds at most.

**The feed shows names and words, not contents.** It has the files and patterns an agent names, and what it says, but never what is in a file or what a tool answered. The squad's own keys are taken out, and so is anything that looks like a common kind of key. An agent that wanted to could still spell a key in a way that nobody recognizes, so the feed stays on the server. Control characters are removed twice, when the feed is written and when it is shown, because a ticket is text from outside and a terminal obeys what it is sent.

## When something goes wrong

| Problem | What happens |
| --- | --- |
| The finished app doesn't start, or a step fails in the browser | The steps are written again, three times at most. Then the ticket goes to a person with the reason |
| The pictures show something wrong | The ticket goes to a person with the pictures and the reason |
| The running demo can't be brought up to date | The report says so. The work itself goes on |
| Usage limit | Uses the next provider, or waits until the reset time that Claude reports |
| Outage | Waits 5 minutes, then longer, up to an hour. Alerts after 5 failures |
| Expired sign-in or no credit | Alerts once, tries again every 15 minutes, and continues once the key works |
| Model refuses | Asks the next provider once, then a person, with the reason |
| Agent stuck or looping | Stops at the time or cost limit, or when the same change comes back twice |
| Stop, restart or reboot | Asks the agent what it has spent, and continues with the same step after the start |
| Crash | Continues from the database, and removes the container it left behind |
| Something else stops a container | Not counted as a failed test. Waits and runs it again |
| Jira or GitHub unreachable | Waits 1, 2, 4 and up to 30 minutes. Alerts after 5 failures |
| Jira key that can only read | `squad check` finds it by sending empty writes to ticket number 0, which can't exist. During work, the log shows Jira's answer |
| Jira refuses to move or assign a ticket | The work goes on, and an alert says what was refused |
| A board without a fitting status | The ticket stays where it is. `squad check` says which one is missing |
| Approved, but GitHub can't merge | Waits up to an hour for checks. Then, or at once for a conflict or an untested commit, the ticket goes back to the person with the reason |
| The reviewing agent keeps objecting | After `review_rounds` repairs the ticket goes to a person with the last objection |
| The reviewing agent approved, but GitHub doesn't merge within an hour | The ticket goes to a person with the reason, as it does at once for a real conflict |
| Dead Jira key | Noticed by a sign-in check, because Jira's search answers a dead key with an empty list |
| The service crashes | systemd starts it again after 10 seconds, then more and more slowly, up to 10 minutes |
| The service itself stops | The hourly comment on the status ticket gets old. `squad health` fails, for a check on the same server |
| Little disk space | No work starts below `min_free_gb`, and an alert goes out. Three images per project are kept, work folders are removed after each step, and containers write no logs |
| The live feed can't be written | The work goes on. The view says where steps are missing |
| A second copy is started | It refuses, because the first holds a lock on the data folder |
| Too many tickets at once | They wait in line. `usd_per_day` limits all of them together over 24 hours |
| That limit is reached | A ticket goes on as soon as its next run fits in: when older spending is more than 24 hours old, when a run cost less than was set aside for it, or right after a restart with a higher limit |

## What the official documentation says

Read on 24 December 2026.

- [Claude Code without a person](https://code.claude.com/docs/en/headless): `claude -p` with JSON output, tool limits and a cost limit. On a failed request `subtype` still says `success`, so the connector checks `is_error`.
- [Signing in on a server](https://code.claude.com/docs/en/authentication): `claude setup-token` makes a token that lasts a year and uses the plan's limits. A Console key is billed per use. The faster `--bare` mode doesn't accept the plan token, so it isn't used.
- [Plan limits](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan): `claude -p` on a plan counts toward the plan's limits.
- [Jira search](https://developer.atlassian.com/cloud/jira/platform/search-and-reconcile/): `/search` is gone, and `/search/jql` may lag behind recent changes.
- [systemd services](https://freedesktop.org/software/systemd/man/255/systemd.service.html): `RestartSteps` and `RestartMaxDelaySec` slow down restarts. With `KillMode=mixed` only the squad gets the stop signal, so Docker's client isn't cut off first.
- [Jira scopes](https://developer.atlassian.com/cloud/jira/platform/scopes-for-oauth-2-3LO-and-forge-apps/): `write:jira-work` covers creating and editing issues. The documentation doesn't name moving and assigning one by one, so `squad check` proves them.
- [Scoped Jira keys](https://support.atlassian.com/atlassian-account/docs/manage-api-tokens-for-your-atlassian-account/): they last a year at most.

## Also worth knowing

- The project's tests run on the base branch first. If they already fail there, no money is spent.
- Dependencies are installed from trusted code, and the tests then run without a network.
- A limit for all tickets together over 24 hours.
- The reviewing agent can be any agent in the settings. There is a connector for one provider so far.
