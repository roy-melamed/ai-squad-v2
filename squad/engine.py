"""The squad itself: which tickets start, what happens next, and what to do when it goes wrong.

    handed over in Jira -> build -> test -> publish -> review -> merged or closed
                             ^________|                  (a person decides)
                          tests failed

With agent_review on, an agent decides about each ticket, and a person about epics:

    ... -> publish -> check -> merging -> merged, or for an epic: review -> merged
              build <-- changes   |                           (a person approves)
               test <-- update <--- newer work came first

With a demo in the project's settings, nothing counts as finished before it was tried:

    ... -> merging -> show -> review, with pictures, for an epic that can be seen
                           -> merged, for a ticket without the label squad-ask, and for what has nothing to show

Every step reads its input from the database and writes its result there, so
the process can die at any line and another one carries on. Any step can also
end in "blocked", which means the ticket needs a person.
"""

import contextlib
import fnmatch
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import threading
import time
import traceback
from dataclasses import replace
from pathlib import Path

from . import http, report
from .agents import Outcome, Task
from .board import Board
from .config import Config, Project, secret
from .errors import LostClaim, NeedsPerson, Rejected, Stopping, Unavailable
from .feed import Feed
from .github import GitHub
from .release import Releases
from .repo import Repo
from .store import ACTIVE, Store

log = logging.getLogger("squad")

QUIET_WAIT = 10 * 60         # shorter waits than this aren't worth a line in Jira
REVIEWABLE = 300_000         # characters of change one review can take in
MERGE_WAIT = 3600            # how long GitHub may take to allow an approved merge
TELL_AFTER = 5               # failed looks in a row before someone is alerted
SIGN_OF_LIFE = 3600          # how often the status ticket is renewed
TOURS = 3                    # times an agent may write the steps for the browser
TOUR_USD = 0.5               # the most one look at the finished work may cost
TOUR_MINUTES = 8
GIVE_UP_TELLING = 50         # about a day of trying to update a ticket that is finished anyway


class Engine:
    def __init__(self, config: Config, store: Store, jira, github, sandbox, agents: dict,
                 stop: threading.Event | None = None, clock=time.time):
        self.config, self.store, self.jira, self.github = config, store, jira, github
        self.sandbox, self.agents, self.clock = sandbox, agents, clock
        self.stop = stop or threading.Event()
        self.feed = Feed(config.data)
        self.board = Board(config, store, jira, github, clock, self.alert)
        self.releases = Releases(config, store, github, self._repo, clock, self.alert)
        self.steps = {"build": self._build, "test": self._test, "publish": self._publish, "check": self._check,
                      "update": self._update, "show": self._show}
        one = config.reviewer  # a bot of its own, used for reviews and nothing else
        self.reviewer = one and GitHub(replace(config.github, app_id=one.app_id, app_key_file=one.app_key_file,
                                               token_file=one.token_file))

    # Looking for work

    def poll(self) -> None:
        """One look at Jira and GitHub. A failed look changes nothing."""
        self.store.set_note("last_poll", self.clock())
        try:
            self.jira.sign_in()
            hits = self.jira.handed(self.config.projects)
            self._look_ok("jira")
        except (Unavailable, Rejected) as error:
            self._look_failed("jira", error)
            hits = []
        for hit in hits:
            self._one_by_one(self.board.consider, hit.key, hit)
        for ticket in self.store.tickets():
            if ticket["state"] in ("review", "merging", "blocked") and ticket["pr_number"]:
                self._one_by_one(self._follow, ticket["key"], ticket)
            elif self._is_evidence(ticket) and ticket["project"] in self.config.projects:
                self._one_by_one(self.board.accepted, ticket["key"], ticket)
            elif ticket["state"] == "epic" and ticket["project"] in self.config.projects:
                self._one_by_one(self.board.lead, ticket["key"], ticket)

    def _one_by_one(self, look, key: str, what) -> None:
        """One odd ticket must not hold up the others."""
        try:
            look(what)
            self._look_ok(key)
        except Unavailable as error:  # the ticket stays exactly as it is
            self._look_failed(key, error)
        except Exception as error:
            log.error("%s: %s", key, traceback.format_exc())
            self.alert(f"odd:{key}", f"{key} can't be read: {error!r}")

    def _follow(self, ticket) -> None:
        """See whether the pull request was merged or closed, and merge it if it was approved: by the reviewing
        agent, or by a person in Jira where no agent reviews.

        If we can't tell, nothing happens.
        """
        key, state, project = ticket["key"], ticket["state"], self.config.projects.get(ticket["project"])
        if not project or state == "blocked" and not project.agent_review:
            return
        pull = self.github.pull(project.repo, ticket["pr_number"])
        if state == "blocked" and (pull["state"] != "merged" or self.jira.read(key, ticket["mark"])):
            return  # a person can settle it by merging, unless they also asked for another round
        verdict = self._verdict(ticket)
        reviewed = ticket["approved"] and verdict.get("good") is True and verdict["commit"] == ticket["commit_sha"]
        # Never reviewed: from before that was switched on, or closed for a moment when its turn came.
        if pull["state"] == "open" and project.agent_review and not (state == "merging" and reviewed):
            self.store.change(key, state, self.clock(), state="check", approved=None, reason=None, stands=None, untold=1)
            return
        if pull["state"] == "open" and ticket["approved"] and (state == "merging" or project.merge_on_approval):
            if not self._merge(ticket, project, pull):
                return
            pull = {"state": "merged"}
        if pull["state"] == "merged" and ticket["commit_sha"]:  # a later round forgets it, and the release must not
            name = f"on base:{ticket['epic'] or key}"
            self.store.set_note(name, sorted({*(self.store.note(name) or ()), ticket["commit_sha"]}))
        if pull["state"] != "open":
            # An epic goes last, so that a crash halfway leaves something to continue from.
            parts = [part for part in self.store.part_of(key) if part["state"] == "review"]
            if all([self.store.change(part["key"], "review", self.clock(), state=pull["state"], untold=1) for part in parts]):
                self.store.change(key, state, self.clock(), **self._ending(ticket, project, pull["state"]), untold=1)

    def _ending(self, ticket, project, end: str) -> dict:
        if project.agent_review and end == "merged" and self.store.note(f"epic:{ticket['key']}"):
            # An epic is a person's to approve.
            return {"state": "show" if project.demo else "review", "approved": None, "pr_number": None}
        if project.demo and end == "merged" and not ticket["epic"]:
            return {"state": "show", "approved": None, "reason": None, "pr_number": None}
        if project.agent_review and end == "closed" and ticket["epic"]:  # or the epic would start it again at once
            return {"state": "blocked", "approved": None, "reason": "its pull request was closed without merging"}
        return {"state": end}

    @staticmethod
    def _is_evidence(ticket) -> bool:
        """Merged work that waits for a person to approve it: an epic, or a ticket with the label for that."""
        return ticket["state"] == "review" and not ticket["pr_number"] and not ticket["epic"]

    def _merge(self, ticket, project, pull) -> bool:
        """Merge exactly what was tested and approved. Anything else goes to a person."""
        key, why = ticket["key"], None
        if pull["head"] != ticket["commit_sha"]:
            why = "the pull request holds a commit that the squad didn't test"
        elif pull["base"] != project.base:
            why = f"the pull request now goes into {pull['base']} instead of {project.base}"
        elif pull["merging"] in ("clean", "has_hooks"):
            try:
                self.github.merge(project.repo, ticket["pr_number"], ticket["commit_sha"])
                log.info("%s merged into %s", key, project.base)
                return True
            except Rejected as error:
                if ticket["state"] == "merging" and error.status in (405, 409) and self.clock() - ticket["approved"] <= MERGE_WAIT:
                    return False  # the base branch just moved, for one. Look again
                why = f"GitHub refused: {error}"
        elif ticket["state"] == "merging" and pull["merging"] in ("behind", "dirty") \
                and self.clock() - ticket["approved"] <= MERGE_WAIT:
            self.store.change(key, "merging", self.clock(), state="update")  # GitHub wants it on top of newer work
            return False
        elif pull["merging"] == "dirty":
            why = f"it conflicts with newer work on {project.base}"
        elif self.clock() - ticket["approved"] > MERGE_WAIT:
            why = "a check on GitHub failed or didn't finish, or GitHub wants another approval"
        to = {"state": "blocked", "reason": f"it was approved but not merged: {why}"} if ticket["state"] == "merging" \
            else {"reason": why}
        if why and self.store.change(key, ticket["state"], self.clock(), approved=None, **to, untold=1):
            log.info("%s was approved but not merged: %s", key, why)
        return False

    # Doing the work

    def work(self) -> bool:
        """Take one ticket as far as it can go now. False if nothing was waiting."""
        free = shutil.disk_usage(self.config.data).free / 1e9
        if free < self.config.limits.min_free_gb:  # a full disk would break the database and everything else here
            self.alert("disk", f"only {free:.1f} GB of disk space is left, so no work starts until there is more")
            return False
        ticket = self.store.claim(self.clock(), self.config.claim_seconds, self.config.limits.usd_per_day)
        if not ticket:
            return False
        with self._holding(ticket) as lost:
            try:
                self._advance(ticket, lost)
            except LostClaim:
                log.warning("%s was taken over by another worker", ticket["key"])
            except Stopping:
                if not lost.is_set():
                    self._release(ticket)
        return True

    def _advance(self, ticket, lost) -> None:
        key = ticket["key"]
        try:
            while True:
                ticket = self.store.ticket(key) if self.store.renew(ticket, self.clock(), self.config.claim_seconds) \
                    else self._lost(key)
                if self.stop.is_set():
                    raise Stopping()
                if ticket["untold"]:
                    self._tell(ticket)
                elif ticket["state"] in ACTIVE:
                    self.steps[ticket["state"]](ticket, self.config.projects[ticket["project"]], lost)
                else:
                    break
                self.store.save(ticket, misses=0)
        except Unavailable as error:
            self._wait_after_miss(ticket, error)
        except Paused as pause:
            log.info("%s waits: %s", key, pause)
            self._wait(ticket, pause.until, str(pause), needs_usd=pause.needs_usd)
        except NeedsPerson as reason:
            log.info("%s blocked: %s", key, reason)
            self.store.save(ticket, state="blocked", reason=str(reason), untold=1, claim_until=0, wait_until=0)
        except (LostClaim, Stopping):
            raise
        except Exception as error:  # a fault in this service must not take the other tickets down
            log.error("%s: %s", key, traceback.format_exc())
            self.alert(f"fault:{key}", f"{key} stopped on a fault in the squad itself: {error!r}")
            self.store.save(ticket, state="blocked", reason=f"a fault in the squad itself ({error!r})",
                            untold=1, claim_until=0, wait_until=0)
        else:
            self._release(ticket)

    def _lost(self, key):
        raise LostClaim(key)

    def _release(self, ticket) -> None:
        with contextlib.suppress(LostClaim):
            self.store.save(ticket, claim_until=0)

    def _wait_after_miss(self, ticket, error) -> None:
        """Could not check. Look again later: after 1, 2, 4 ... and at most 30 minutes."""
        misses = ticket["misses"] + 1
        log.info("%s could not go on (%d in a row): %s", ticket["key"], misses, error)
        if misses >= TELL_AFTER:
            self.alert(f"stuck:{ticket['key']}", f"{ticket['key']} has been waiting: {error}")
        if misses >= GIVE_UP_TELLING and ticket["state"] not in ACTIVE:  # deleted in Jira, most likely
            self.store.save(ticket, untold=0)
        self._wait(ticket, self.clock() + min(60 * 2 ** (misses - 1), 1800), str(error), misses=misses)

    def _wait(self, ticket, until: float, reason: str, needs_usd: float | None = None, **also) -> None:
        # Only a ticket still being worked on gets a "waiting" note. One in review keeps its report.
        if ticket["state"] in ACTIVE and (needs_usd or until - self.clock() >= QUIET_WAIT):
            told, also["reason"] = ticket["reason"], reason  # saved after the note, so what is saved was also told
            if not needs_usd or told != reason:  # without a time in it, the same note needs no second writing
                try:
                    self._write_comment(dict(ticket) | {"reason": reason, "wait_until": until, "needs_usd": needs_usd})
                except (Unavailable, Rejected):
                    if needs_usd:  # it may wait for hours, so try again to say so
                        until, needs_usd, also["reason"] = self.clock() + QUIET_WAIT, None, told
        self.store.save(ticket, wait_until=until, claim_until=0, needs_usd=needs_usd, **also)

    @contextlib.contextmanager
    def _holding(self, ticket):
        """Keep renewing the claim while we work. If it is lost, running containers are stopped."""
        lost, finished = threading.Event(), threading.Event()

        def renew():
            good_until = time.monotonic() + self.config.claim_seconds
            while not finished.wait(self.config.claim_seconds / 4):
                try:
                    held = self.store.renew(ticket, self.clock(), self.config.claim_seconds)
                    good_until = time.monotonic() + self.config.claim_seconds
                except sqlite3.Error as error:
                    log.warning("%s claim not renewed: %s", ticket["key"], error)
                    held = time.monotonic() < good_until
                if not held:
                    lost.set()
                    return
        thread = threading.Thread(target=renew, daemon=True)
        thread.start()
        try:
            yield lost
        finally:
            finished.set()
            thread.join()

    # Step 1: an agent writes the change

    def _build(self, ticket, project: Project, lost) -> None:
        repo = self._repo(project)
        if not ticket["base_sha"]:
            before = [part for part in self.store.part_of(ticket["epic"]) if part["state"] == "review"] \
                if ticket["epic"] and not project.agent_review else []
            root = before[-1]["root_sha"] if before else repo.fetch()  # the parts of an epic build on each other
            ticket = self.store.save(ticket, base_sha=before[-1]["commit_sha"] if before else root, root_sha=root)
        elif not ticket["root_sha"]:  # another round on an open pull request
            ticket = self.store.save(ticket, root_sha=repo.common(ticket["base_sha"], repo.fetch()))
        base = ticket["base_sha"]
        self._check_base(ticket, project, repo, lost)
        agent = self._choose_agent(ticket)
        usd, seconds = self._allowance(ticket)

        if ticket["reason"]:  # it was waiting, and now it isn't
            ticket = self.store.save(ticket, reason=None)
        with self._files(repo, ticket, ticket["commit_sha"] or base) as folder:
            self._run_agent(ticket, project, repo, agent, folder, usd, seconds, lost)

    def _run_agent(self, ticket, project, repo, agent, folder, usd, seconds, lost) -> None:
        base = ticket["base_sha"]
        task = Task(f"{ticket['key']}", report.prompt(ticket, project, ticket["feedback"], self._asked(ticket), self._found(ticket)),
                    folder, usd, seconds, self._level(ticket))
        result = self._call(ticket, agent, task, lost)
        if result.outcome is not Outcome.DONE:
            return self._no_change(ticket, agent, result)
        self._agent_ok(agent)

        for path in result.delete:
            target = (folder / path).parent.resolve() / Path(path).name  # a link itself, not what it points to
            if folder.resolve() in target.parents and (target.is_file() or target.is_symlink()):
                target.unlink()
        said = f"{ticket['title']}\n{result.text}\n{result.how_to_try}"
        try:
            message = report.quiet(f"{ticket['key']}: {ticket['title']}\n\n{result.text}\n")
            commit, tree, left_out = repo.commit(folder, base, message)
        except Unavailable as error:  # trying again would pay for the same work again
            raise NeedsPerson(f"the change could not be recorded: {error}") from None
        again, changed = self._verdict(ticket), True
        if project.agent_review and ticket["pr_number"] and not repo.changes(base, commit):
            # Nothing to change in what is already published, so the reviewing agent looks at that again.
            if self._shows_a_key(said):
                raise NeedsPerson("the agent's report contains one of the squad's own keys")
            commit, changed = base, False
        else:
            self._inspect(ticket, project, repo, commit, tree, result, said)
        whole = again or not changed
        summary = f"{ticket['summary']}\nAfter the review: {result.text}" if again else result.text
        # After a review the reports still describe the whole change, not only the last repair.
        self.store.save(ticket, state="test", commit_sha=commit, trees=json.dumps(json.loads(ticket["trees"]) + [tree]),
                        summary=summary if changed else ticket["summary"] or result.text,
                        how_to_try=result.how_to_try if changed and result.how_to_try or not whole else ticket["how_to_try"],
                        files=report.files_line(repo.changes(ticket["root_sha"] if whole else base, commit), left_out),
                        verdict=json.dumps(again | {"commit": None}) if again else None)

    def _call(self, ticket, agent, task: Task, lost):
        """One paid call to an agent, written down before and after."""
        usd = task.usd
        run = self.store.run_started(ticket, agent.name, usd, self.config.limits.usd_per_day, self.clock())
        if run is None:
            why = f"the squad reached its limit of ${self.config.limits.usd_per_day:.2f} for 24 hours"
            self.alert("day", why)
            raise Paused(self.clock(), why, needs_usd=usd)  # nobody knows when, so claim() looks for the room
        log.info("%s run %d with %s (%s), at most $%.2f", ticket["key"], run, agent.name, task.level, usd)
        live = self.feed.follow(self._keys, run=run, key=ticket["key"], title=ticket["title"], agent=agent.name,
                                level=task.level, role="reviewer" if task.review else "builder")
        ended = "cut off",
        try:
            result = agent.run(replace(task, live=live), lost)
            ended = {True: "approved", False: "changes"}.get(result.approved, result.outcome.value), result.text, result.cost_usd
        except Unavailable:
            self.store.run_ended(run, "not started", 0, self.clock())
            raise
        except Stopping as stop:
            ended = "cut off", "", stop.cost_usd
            self.store.run_ended(run, "stopped", stop.cost_usd, self.clock())
            raise
        except Exception:
            self.store.run_ended(run, "fault", None, self.clock())
            raise
        else:
            self.store.run_ended(run, result.outcome.value, result.cost_usd, self.clock())
        finally:
            live.end(*ended)
        log.info("%s run %d: %s", ticket["key"], run, result.outcome.value)
        return result

    @staticmethod
    def _verdict(ticket) -> dict:
        """What the reviewing agent said last in this round, or nothing."""
        return json.loads(ticket["verdict"] or "{}")

    def _check_base(self, ticket, project, repo, lost) -> None:
        """If the tests already fail without us, say so before spending anything."""
        note = self._passed(project, ticket["base_sha"])
        if self.store.note(note) or ticket["fixes"]:  # or it passed at the start of this round
            return
        check = self._run_tests(ticket, project, repo, ticket["base_sha"], lost)
        if check.code or check.timed_out:
            self.store.save(ticket, feedback=check.output[-4000:])
            raise NeedsPerson(f"the project's tests already fail on {project.base}, before any change")
        self.store.set_note(note, True)

    def _passed(self, project, commit: str) -> str:
        return f"base:{project.key}:{commit}:{project.image}:{project.test}"

    def _choose_agent(self, ticket):
        refused = json.loads(ticket["refused"]) if ticket["state"] == "build" else {}
        names = self.config.builders if ticket["state"] == "build" else (self.config.reviewer.agent,)
        willing = [name for name in names if name not in refused]
        if not willing:
            raise NeedsPerson("; ".join(f"{name} declined this ticket: {why}" for name, why in refused.items()))
        pauses = {name: self.store.note(f"pause:{name}") for name in willing}
        for name in willing:
            if not pauses[name] or pauses[name]["until"] <= self.clock():
                return self.agents[name]
        first = min(willing, key=lambda name: pauses[name]["until"])
        raise Paused(pauses[first]["until"], pauses[first]["why"])

    def _level(self, ticket) -> str:
        """How strong a model the ticket gets. If light work fails its tests, it wasn't that light."""
        level = self.store.note(f"level:{ticket['key']}") or "standard"
        return "standard" if level == "light" and (ticket["fixes"] or ticket["verdict"]) else level

    def _allowance(self, ticket) -> tuple[float, float]:
        """What this run may cost, in dollars and seconds."""
        limits, spent = self.config.limits, self.store.spent(ticket)
        if spent["vanished"] >= 3:
            raise NeedsPerson("the service stopped in the middle of this ticket three times, so the ticket may be the cause")
        usd = min(limits.usd_per_run, limits.usd_per_ticket - spent["usd"])
        minutes = min(limits.minutes_per_run, limits.minutes_per_ticket - spent["minutes"])
        if usd < 0.05 or minutes < 0.5:
            raise NeedsPerson(f"it reached the limit for one ticket, all rounds together (${limits.usd_per_ticket:.2f} or "
                              f"{limits.minutes_per_ticket:.0f} minutes). Another round needs a higher limit in the settings")
        return usd, minutes * 60

    def _no_change(self, ticket, agent, result) -> None:
        """The agent came back without a change. Each cause has its own answer."""
        kind, name = result.outcome, agent.name
        if self._shows_a_key(result.text):
            raise NeedsPerson(f"{name} ended with {kind.value}, and its message showed one of the squad's own keys")
        if kind in (Outcome.LIMIT, Outcome.OUTAGE, Outcome.SIGN_IN):
            again = result.retry_at if result.retry_at and result.retry_at > self.clock() else None
            count = (self.store.note(f"pause:{name}") or {"count": 0})["count"] + 1
            wait = min(5 * 60 * 2 ** (count - 1), 3600) if kind is Outcome.OUTAGE else 15 * 60
            until = again + 60 if again else self.clock() + wait
            self.store.set_note(f"pause:{name}", {"until": until, "why": f"{name}: {result.text[:200]}", "count": count})
            if kind is Outcome.OUTAGE and count >= TELL_AFTER:
                self.alert(f"outage:{name}", f"{name} has failed {count} times in a row: {result.text[:200]}")
            if until - self.clock() > 6 * 3600:
                self.alert(f"limit:{name}", f"{name} is at its usage limit until {report.when(until)}")
            if kind is Outcome.SIGN_IN:
                self.alert(f"sign-in:{name}", f"{name} can't sign in or has no credit left: {result.text[:200]}")
            return  # the ticket stays in "build", so the next pass picks another agent or waits
        if kind is Outcome.REFUSED and ticket["state"] in ("check", "show"):
            raise NeedsPerson(f"{name} declined to {'review this change' if ticket['state'] == 'check' else 'try the finished work'}: {result.text}")
        if kind is Outcome.REFUSED:
            refused = json.loads(ticket["refused"]) | {name: result.text[:300]}
            self.store.save(ticket, refused=json.dumps(refused))
            return
        if kind is Outcome.QUESTION:
            asked = self._asked(ticket) | {str(ticket["round"]): result.text}  # the answer alone may only say "yes"
            self.store.set_note(f"asked:{ticket['key']}", asked)
            raise NeedsPerson(f"the agent asks: {result.text}")
        if kind is Outcome.BROKEN:
            if self.store.outcomes(ticket, kind.value) >= 3:
                raise NeedsPerson(f"{name} failed three times without a usable answer. {result.text}")
            raise Unavailable(result.text)
        raise NeedsPerson(f"the agent was stopped before it finished. {result.text}")

    def _asked(self, ticket) -> dict[str, str]:
        """The questions agents asked about this ticket so far, by round."""
        return self.store.note(f"asked:{ticket['key']}") or {}

    def _agent_ok(self, agent) -> None:
        for note in ("pause", "alert:sign-in", "alert:outage", "alert:limit"):
            self.store.set_note(f"{note}:{agent.name}", None)

    def _inspect(self, ticket, project, repo, commit, tree, result, said) -> None:
        """Rules for every change, checked on the commit itself and not on the agent's word."""
        changes = repo.changes(ticket["base_sha"], commit)
        if not changes:
            raise NeedsPerson(f"the agent changed nothing. It said: {result.text}")
        if tree in json.loads(ticket["trees"]):
            raise NeedsPerson("the agent is going round in circles: it returned the same change again")
        for change in changes:
            if any(fnmatch.fnmatch(change.path, pattern) for pattern in project.protected):
                raise NeedsPerson(f"the change touches a protected file: {change.path}")
            if change.kind != "D" and change.mode not in ("100644", "100755"):
                raise NeedsPerson(f"the change adds something other than a plain file: {change.path}")
        if self._shows_a_key(repo.patch(ticket["base_sha"], commit) + said):
            raise NeedsPerson("the change contains one of the squad's own keys, so it was not published")

    def _keys(self) -> list[str]:
        """The squad's own keys, as they are in their files."""
        files = [self.config.jira.token_file, self.config.github.token_file, self.config.github.app_key_file,
                 *(settings.get("key_file") for settings in self.config.agents.values())]
        if self.config.reviewer:
            files += [self.config.reviewer.app_key_file, self.config.reviewer.token_file]
        return [secret(file) for file in files if file]

    def _shows_a_key(self, text: str) -> bool:
        # The longest line is enough to recognize a key that spans several lines.
        lines = [max(key.splitlines() or [""], key=len) for key in self._keys()]
        return any(line in text for line in lines if len(line) >= 8)

    # Step 2: the service runs the project's tests

    def _test(self, ticket, project: Project, lost) -> None:
        repo = self._repo(project)
        check = self._run_tests(ticket, project, repo, ticket["commit_sha"], lost)
        if not check.code and not check.timed_out:
            self.store.set_note(self._passed(project, ticket["commit_sha"]), True)
            self.store.save(ticket, state="publish", feedback=None,
                            tests=f"`{project.test}` passed in {check.seconds:.0f} s, run by the squad with no network")
            return
        why = f"\n(stopped after {self.config.limits.minutes_per_test:g} minutes)" if check.timed_out else ""
        feedback = check.output[-12000:] + why
        if ticket["fixes"] >= self.config.limits.fix_rounds:
            self.store.save(ticket, feedback=feedback)
            raise NeedsPerson(f"the tests still fail after {ticket['fixes']} attempts to fix them")
        self.store.save(ticket, state="build", feedback=feedback, fixes=ticket["fixes"] + 1)

    def _run_tests(self, ticket, project, repo, commit, lost):
        # Setup has a network, so it only ever sees the base branch and never an agent's work.
        root = ticket["root_sha"] or ticket["base_sha"]
        with self._files(repo, ticket, root) as folder:
            image = self.sandbox.prepare(project, root, folder, lost)
        with self._files(repo, ticket, commit) as folder:
            return self.sandbox.test(image, project, folder, ticket["key"],
                                     self.config.limits.minutes_per_test * 60, lost)

    # Step 3: a pull request

    def _publish(self, ticket, project: Project, lost) -> None:
        part = ticket["epic"] and not project.agent_review
        whole = self.store.ticket(ticket["epic"]) if part else ticket
        branch = whole["branch"] or f"squad/{whole['key']}" + (f"-{whole['round']}" if whole["round"] > 1 else "")
        after = ticket["top_sha"] or (ticket["base_sha"] if ticket["base_sha"] != ticket["root_sha"] else None)
        self._once(ticket, f"push {ticket['commit_sha']}", lambda: None, lambda: self._repo(project).push(ticket["commit_sha"], branch, after))
        if part:
            self.store.save(ticket, state="review", top_sha=ticket["commit_sha"], reason=None, untold=1)
            log.info("%s ready, as a part of %s", ticket["key"], ticket["epic"])
            return
        body = report.pull_body(ticket, self.store.spent(ticket, parts=True), self.config.jira.link(ticket["key"]))
        pull = self._once(
            ticket, "pull request", lambda: self.github.find_pull(project.repo, branch),
            lambda: self.github.open_pull(project.repo, branch, project.base,
                                          report.quiet(f"{ticket['key']}: {ticket['title']}")[:250], body))
        if ticket["pr_number"]:  # another round on the same pull request
            self.github.edit_pull(project.repo, pull["number"], body)
        self.store.save(ticket, state="check" if project.agent_review else "review", pr_url=pull["url"], pr_number=pull["number"], branch=branch,
                        top_sha=ticket["commit_sha"], reason=None, untold=1)
        log.info("%s ready for review: %s", ticket["key"], pull["url"])

    # Step 4, where agent_review is on: another agent reviews it, with a bot of its own

    def _check(self, ticket, project: Project, lost) -> None:
        verdict, commit = self._verdict(ticket), ticket["commit_sha"]
        if self.github.pull(project.repo, ticket["pr_number"])["state"] != "open":  # a person was faster
            self.store.save(ticket, state="merging")  # without an approval: opened again, it comes back here
            return
        if verdict.get("commit") != commit:
            result = self._ask_reviewer(ticket, project, lost)
            if not result:
                return
            verdict = {"commit": commit, "good": result.approved is True, "text": result.text,
                       "objections": verdict.get("objections", 0) + (result.approved is not True)}
            ticket = self.store.save(ticket, verdict=json.dumps(verdict))  # before it is posted, so it is paid for once
        good, args = verdict["good"], (project.repo, ticket["pr_number"], commit, verdict["good"])
        self._once(ticket, f"review {commit} {good}", lambda: self.reviewer.find_review(*args),
                   lambda: self.reviewer.add_review(*args, report.quiet(verdict["text"])))
        log.info("%s %s by the reviewing agent", ticket["key"], "approved" if good else "sent back")
        if good:
            self.store.save(ticket, state="merging", approved=self.clock(), reason=None, untold=1)
        elif verdict["objections"] > self.config.limits.review_rounds:
            raise NeedsPerson(f"the reviewing agent still objects after {verdict['objections'] - 1} attempts to settle it: {verdict['text']}")
        else:
            self.store.save(ticket, state="build", base_sha=commit, feedback=None, fixes=0, reason=None, untold=1)

    def _ask_reviewer(self, ticket, project, lost):
        repo, agent = self._repo(project), self._choose_agent(ticket)
        patch = repo.patch(ticket["root_sha"] or ticket["base_sha"], ticket["commit_sha"])
        patch = patch.encode("utf-8", "surrogateescape").decode("utf-8", "replace")  # pictures and old encodings
        if len(patch) > REVIEWABLE:
            raise NeedsPerson(f"the change is too large for one review ({len(patch)} characters). Split the ticket")
        usd, seconds = self._allowance(ticket)
        with self._files(repo, ticket, ticket["commit_sha"]) as folder:
            result = self._call(ticket, agent, Task(ticket["key"], report.review_prompt(ticket, patch, self._verdict(ticket)),
                                                    folder, usd, seconds, self.config.reviewer.level, review=True), lost)
        if result.outcome is not Outcome.DONE:
            return self._no_change(ticket, agent, result)
        self._agent_ok(agent)
        if self._shows_a_key(result.text):
            raise NeedsPerson("the review contains one of the squad's own keys, so it was not published")
        return result

    def _update(self, ticket, project: Project, lost) -> None:
        """Newer work reached the base branch first. Take it in, then test and review the result like any change."""
        repo, commit = self._repo(project), ticket["commit_sha"]
        root = repo.fetch()
        merged = repo.merge(commit, root, f"Merge {project.base} into {ticket['key']}\n")
        if not merged:
            raise NeedsPerson(f"it conflicts with newer work on {project.base}. To build it again on top of that, close its "
                              "pull request first")
        if merged == commit:  # GitHub hasn't noticed yet
            self.store.save(ticket, state="merging")
            return
        self.store.save(ticket, state="test", commit_sha=merged, base_sha=merged, root_sha=root, approved=None, fixes=0)

    # Step 5, where the project has a demo: try the finished work the way a person would

    def _show(self, ticket, project: Project, lost) -> None:
        """Start what is merged now, try it, and keep the pictures and API calls for the person who approves it.

        Each part is written down, so that a restart or a pause doesn't pay for it again.
        """
        key, repo = ticket["key"], self._repo(project)
        seen = self.store.note(f"show:{key}")
        if not seen or seen["round"] != ticket["round"]:
            seen = {"round": ticket["round"], "commit": repo.fetch(), "visible": self._touches(ticket, repo, project.demo.visible),
                    "api": self._touches(ticket, repo, project.demo.api), "tries": 0, "others": ticket["reason"]}
            self.store.set_note(f"show:{key}", seen)

        def keep(**more):
            seen.update(more)
            self.store.set_note(f"show:{key}", seen)

        def wrong(why: str):
            keep(why=why)
            raise NeedsPerson(why)

        place = self.config.data / "pictures" / key
        if "steps" not in seen and (seen["visible"] or seen.get("api")):
            result = self._look(ticket, project, repo, seen["commit"], report.tour_prompt(self._wanted(ticket), project, seen.get("error")),
                                lost, tour=True)
            if not result:
                return
            if result.tour or seen["visible"] or seen["tries"]:
                keep(steps=list(result.tour))
            else:
                log.info("%s changes nothing that a caller of the API would notice, the agent says", key)
                keep(api=False)
        evidence = seen["visible"] or seen.get("api", False)  # without anything to look at, a person has nothing to approve
        asks = evidence and bool(self.store.note(f"epic:{key}") or self.store.note(f"ask:{key}"))  # and small work asks nobody
        if "steps" not in seen:
            keep(steps=[{"do": "open", "on": project.demo.path}, {"do": "picture", "text": "The demo still opens"}])
        if "pictures" not in seen:
            shown = self._try(ticket, project, repo, seen, lost)
            error = shown.error or ("" if shown.pictures or shown.calls else "the steps take no picture and show no API call")
            if error and shown.started and evidence and seen["tries"] + 1 < TOURS:
                del seen["steps"]  # the steps may be wrong, or the work. An agent looks at what happened
                return keep(tries=seen["tries"] + 1, error=f"{error}\nThe page then showed:\n{shown.shows}")
            if error:
                wrong(f"the finished work {'does not do what it should' if shown.started else 'does not start'}: {error}")
            shutil.rmtree(place, ignore_errors=True)
            place.mkdir(parents=True)
            for number, (_, picture, _) in enumerate(shown.pictures, 1):
                (place / f"{number}.jpg").write_bytes(picture)
            keep(pictures=[{"caption": caption, "shows": words} for caption, _, words in shown.pictures],
                 calls=list(shown.calls), faults=list(shown.faults))
        if evidence and "good" not in seen:
            result = self._look(ticket, project, repo, seen["commit"], report.look_prompt(self._wanted(ticket), seen), lost, place)
            if not result:
                return
            keep(good=result.approved is True, text=result.text)
        for number, picture in enumerate(seen["pictures"], 1):
            if "link" not in picture:
                name = f"{key}-{ticket['round']}-{seen['commit'][:7]}-{number}.jpg"
                picture |= self._once(ticket, f"picture {name}", lambda: self.jira.find_picture(key, name),
                                      lambda: self.jira.add_picture(key, name, (place / f"{number}.jpg").read_bytes()))
                keep()
        if not seen.get("good", True):
            wrong(f"it was tried and isn't right yet: {seen['text']}")
        if project.demo.update and "demo" not in seen:
            keep(demo=self._update_demo(project, seen["commit"]))
        shutil.rmtree(place, ignore_errors=True)
        self.store.save(ticket, state="review" if asks else "merged", reason=seen["others"] if asks else None, untold=1)
        log.info("%s was tried%s", key, " and waits for a person" if asks else "")

    def _touches(self, ticket, repo, patterns) -> bool:
        """Whether any of this work changed a file like these. If we can't tell, it did."""
        for part in [*self.store.part_of(ticket["key"]), ticket]:
            if part["state"] not in ("merged", "show") or not part["commit_sha"]:
                continue
            try:
                changes = repo.changes(part["root_sha"] or part["base_sha"], part["commit_sha"])
            except Unavailable:
                return True
            if any(fnmatch.fnmatch(change.path, pattern) for change in changes for pattern in patterns):
                return True
        return False

    def _wanted(self, ticket) -> list[dict]:
        """What was asked for: the ticket itself, and for an epic its tickets too."""
        parts = [part for part in self.store.part_of(ticket["key"]) if part["state"] == "merged"]
        return [{"key": one["key"], "title": one["title"], "text": one["body"]} for one in (ticket, *parts)]

    def _look(self, ticket, project, repo, commit, prompt: str, lost, pictures: Path | None = None, tour: bool = False):
        """Ask an agent about the finished work: for the steps of a tour, or for its opinion on the pictures."""
        agent = self._choose_agent(ticket)
        usd, seconds = self._allowance(ticket)
        with self._files(repo, ticket, commit) as folder:
            if pictures:
                shutil.copytree(pictures, folder / report.PICTURES, dirs_exist_ok=True)
            result = self._call(ticket, agent, Task(ticket["key"], prompt, folder, min(usd, TOUR_USD), seconds,
                                                    self.config.reviewer.level, review=not tour, tour=tour), lost)
        if result.outcome is not Outcome.DONE:
            return self._no_change(ticket, agent, result)
        self._agent_ok(agent)
        if self._shows_a_key(result.text + json.dumps(result.tour)):
            raise NeedsPerson("the report on the finished work contains one of the squad's own keys")
        return result

    def _try(self, ticket, project, repo, seen, lost):
        with self._files(repo, ticket, seen["commit"]) as folder:
            image = self.sandbox.prepare(project, seen["commit"], folder, lost)
        with self._files(repo, ticket, seen["commit"]) as folder:
            return self.sandbox.show(image, project, folder, ticket["key"], seen["steps"], self.config.browser_image,
                                     TOUR_MINUTES * 60, lost)

    @staticmethod
    def _update_demo(project, commit: str) -> str:
        """Bring the demo that people open up to date. The command is the owner's own, from the settings."""
        try:
            done = subprocess.run(["sh", "-c", project.demo.update], env={**os.environ, "SQUAD_COMMIT": commit}, timeout=900,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        except subprocess.TimeoutExpired:
            return "NOT updated: it took more than 15 minutes"
        last = (done.stdout.strip().splitlines() or ["no reason given"])[-1][:300]
        log.info("the demo of %s: %s", project.key, last)
        return last if not done.returncode else f"NOT updated: {last}"

    def _found(self, ticket) -> str:
        """What was wrong with the finished work of the round before, for whoever repairs it."""
        seen = self.store.note(f"show:{ticket['key']}")
        return seen.get("why", "") if seen and seen["round"] == ticket["round"] - 1 else ""

    def _once(self, ticket, name: str, find, do):
        """Write down what we are about to do, look whether it already happened, then do it.

        If the process dies or an answer is lost halfway, the next try finds the
        first result and doesn't do it twice.
        """
        before = self.store.action(ticket, name)
        if before and before["result"] is not None:
            return json.loads(before["result"])
        self.store.action_started(ticket, name, self.clock())
        self.store.save(ticket, claim=ticket["claim"])  # raises if the claim has moved on
        result = find() or do()
        self.store.action_done(ticket, name, result or {})
        return result

    # Telling people

    def _tell(self, ticket) -> None:
        """Make the ticket's label, comment, status and person match the database."""
        state = {"review": "review", "blocked": "blocked", "merged": "done", "closed": ""}.get(ticket["state"], "working")
        try:
            place, target, approve = self.board.look(ticket)
            self.jira.show(ticket["key"], state, remove_ready=state == "working")
            ticket = self._write_comment(ticket, approve)
            ticket = self.board.put(ticket, place, target)  # last, so whoever gets it finds the report there
        except Rejected as error:  # keep trying, slowly: the work itself is safe in the database
            raise Unavailable(f"Jira refused the squad's report. {error}") from None
        self.store.save(ticket, untold=0)

    def _write_comment(self, ticket, approve: str | None = None):
        key, project = ticket["key"], self.config.projects.get(ticket["project"])
        merges = project and (project.merge_on_approval or project.agent_review)
        evidence = self._is_evidence(ticket)
        after = ("The squad merges it as soon as GitHub allows." if merges else "Merge the pull request to finish.") \
            if ticket["approved"] else self.board.evidence_step(approve) if evidence else self.board.next_step(project, approve) if project else ""
        if evidence and project and project.release and not ticket["approved"]:
            after += f" Approving it also releases it{' to production' if project.deploy else f' into {project.release}'}."
        where = self.releases.text(ticket)
        lines = report.jira_comment(ticket, self.store.spent(ticket, parts=True), self.jira.name, after,
                                    [part for part in self.store.part_of(key) if part["state"] == "merged"] if evidence else (),
                                    self._shown(ticket), where)
        title = self.jira.title(key, ticket["round"])
        ticket = self.store.save(ticket, comment_id=self.jira.put_comment(key, title, lines, ticket["comment_id"]))
        self.store.set_note(f"release told:{key}", where)
        return ticket

    def _shown(self, ticket) -> dict | None:
        """What came of trying this round's work in a browser, if it got that far."""
        seen = self.store.note(f"show:{ticket['key']}")
        return seen if seen and seen["round"] == ticket["round"] else None

    def sign_of_life(self, running: bool = True) -> None:
        """Renew one comment on the status ticket every hour. When it gets old, the squad has stopped."""
        key, now = self.config.jira.status_ticket, self.clock()
        if not key or running and now - (self.store.note("sign_of_life") or 0) < SIGN_OF_LIFE:
            return
        lines = report.status_comment(running, now, self.store.tickets(), self.store.spent_since(now - 24 * 3600),
                                      self.config.limits.usd_per_day)
        try:
            comment = self.jira.put_comment(key, "AI squad status", lines, self.store.note("status_comment"))
        except (Unavailable, Rejected) as error:
            log.warning("the status ticket was not updated: %s", error)
            return
        self.store.set_note("status_comment", comment)
        self.store.set_note("sign_of_life", now if running else None)

    def alert(self, name: str, text: str) -> None:
        """Message a person outside Jira, at most once a day for the same thing."""
        sent = self.store.note(f"alert:{name}")
        if sent and self.clock() - sent < 24 * 3600:
            return
        log.error("ALERT %s", text)
        ways, sent = [], 0
        if self.config.alert_url:
            ways.append(lambda: http.call("POST", self.config.alert_url, {}, {"text": f"AI squad: {text}"}, read=False))
        if self.config.jira.status_ticket:  # a new comment, so Jira mails whoever watches the ticket
            ways.append(lambda: self.jira.add_comment(self.config.jira.status_ticket, "AI squad alert", [text]))
        for send in ways:
            try:
                send()
                sent += 1
            except Exception as error:
                log.error("the alert could not be sent: %s", error)
        if sent or not ways:  # otherwise it goes out next time
            self.store.set_note(f"alert:{name}", self.clock())

    def _look_failed(self, name: str, error) -> None:
        count = (self.store.note(f"misses:{name}") or 0) + 1
        self.store.set_note(f"misses:{name}", count)
        log.warning("could not look at %s (%d in a row): %s", name, count, error)
        if count >= TELL_AFTER:
            self.alert(name, f"{count} looks at {name} failed in a row: {error}")

    def _look_ok(self, name: str) -> None:
        if self.store.note(f"misses:{name}"):
            self.store.set_note(f"misses:{name}", None)
            self.store.set_note(f"alert:{name}", None)

    # Places

    def _repo(self, project: Project) -> Repo:
        return Repo(self.config.data / "git" / f"{project.key}.git", f"{self.config.github.git}/{project.repo}.git",
                    lambda: self.github.key(project.repo), project.base)

    @contextlib.contextmanager
    def _files(self, repo: Repo, ticket, commit: str):
        """The files of one commit in a folder of their own, gone again afterwards."""
        # Named after the claim, so a worker that lost the ticket can't touch its successor's files.
        place = self.config.data / "work" / f"{ticket['key']}.{ticket['claim'][:8]}"
        for old in place.parent.glob(f"{ticket['key']}.*"):
            shutil.rmtree(old, ignore_errors=True)
        try:
            yield repo.export(commit, place / "files")
        finally:
            shutil.rmtree(place, ignore_errors=True)


class Paused(Exception):
    """Nothing is wrong with the ticket. It continues by itself at a known time, or once the squad may spend needs_usd."""

    def __init__(self, until: float, why: str, needs_usd: float | None = None):
        super().__init__(why)
        self.until, self.needs_usd = until, needs_usd
