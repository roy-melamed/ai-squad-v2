"""The squad itself: which tickets start, what happens next, and what to do when it goes wrong.

    labelled in Jira -> build -> test -> publish -> review -> merged or closed
                          ^________|                  (a person decides)
                       tests failed

Every step reads its input from the database and writes its result there, so
the process can die at any line and another one carries on. Any step can also
end in "blocked", which means the ticket needs a person.
"""

import contextlib
import fnmatch
import json
import logging
import shutil
import sqlite3
import threading
import time
import traceback
from pathlib import Path

from . import http, report
from .agents import Outcome, Task
from .config import Config, Project, secret
from .errors import LostClaim, NeedsPerson, Rejected, Stopping, Unavailable
from .repo import Repo
from .store import ACTIVE, Store

log = logging.getLogger("squad")

QUIET_WAIT = 10 * 60         # shorter waits than this aren't worth a line in Jira
TELL_AFTER = 5               # failed looks in a row before someone is alerted
SIGN_OF_LIFE = 3600          # how often the status ticket is renewed
GIVE_UP_TELLING = 50         # about a day of trying to update a ticket that is finished anyway


class Engine:
    def __init__(self, config: Config, store: Store, jira, github, sandbox, agents: dict,
                 stop: threading.Event | None = None, clock=time.time):
        self.config, self.store, self.jira, self.github = config, store, jira, github
        self.sandbox, self.agents, self.clock = sandbox, agents, clock
        self.stop = stop or threading.Event()
        self.steps = {"build": self._build, "test": self._test, "publish": self._publish}

    # Looking for work

    def poll(self) -> None:
        """One look at Jira and GitHub. A failed look changes nothing."""
        self.store.set_note("last_poll", self.clock())
        try:
            self.jira.sign_in()
            keys = self.jira.labelled(self.config.projects)
            self._look_ok("jira")
        except (Unavailable, Rejected) as error:
            self._look_failed("jira", error)
            keys = []
        for key in keys:
            self._one_by_one(self._consider, key)
        for ticket in self.store.tickets():
            if ticket["state"] == "review" and ticket["pr_number"]:
                self._one_by_one(self._follow, ticket["key"])

    def _one_by_one(self, look, key: str) -> None:
        """One odd ticket must not hold up the others."""
        try:
            look(key)
            self._look_ok(key)
        except Unavailable as error:  # the ticket stays exactly as it is
            self._look_failed(key, error)
        except Exception as error:
            log.error("%s: %s", key, traceback.format_exc())
            self.alert(f"odd:{key}", f"{key} can't be read: {error!r}")

    def _consider(self, key: str) -> None:
        row = self.store.ticket(key)
        if row and row["state"] in ACTIVE or key == self.config.jira.status_ticket:
            return
        found = self.jira.read(key)
        if not found:
            return  # search was behind: the label is already gone
        if found.problem:
            self.alert(f"not started:{key}", f"{key} was not started: {found.problem}")
            return
        self.store.set_note(f"level:{key}", found.level)
        if self.store.start_round(key, key.rsplit("-", 1)[0], found.title, found.body, self.clock()):
            log.info("%s picked up", key)

    def _follow(self, key: str) -> None:
        """See whether a person merged or closed the pull request. If we can't tell, nothing happens."""
        ticket = self.store.ticket(key)
        project = self.config.projects.get(ticket["project"])
        state = self.github.pull_state(project.repo, ticket["pr_number"]) if project else "open"
        if state in ("merged", "closed"):
            self.store.settle(key, state, self.clock())

    # Doing the work

    def work(self) -> bool:
        """Take one ticket as far as it can go now. False if nothing was waiting."""
        free = shutil.disk_usage(self.config.data).free / 1e9
        if free < self.config.limits.min_free_gb:  # a full disk would break the database and everything else here
            self.alert("disk", f"only {free:.1f} GB of disk space is left, so no work starts until there is more")
            return False
        ticket = self.store.claim(self.clock(), self.config.claim_seconds)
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
            self._wait(ticket, pause.until, str(pause))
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

    def _wait(self, ticket, until: float, reason: str, **also) -> None:
        # Only a ticket still being worked on gets a "waiting" note. One in review keeps its report.
        tell = until - self.clock() >= QUIET_WAIT and ticket["state"] in ACTIVE
        if tell:
            ticket = self.store.save(ticket, reason=reason, wait_until=until, **also)
            with contextlib.suppress(Unavailable, Rejected):
                self._write_comment(ticket)
        self.store.save(ticket, wait_until=until, claim_until=0, **also)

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
            ticket = self.store.save(ticket, base_sha=repo.fetch())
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
        task = Task(f"{ticket['key']}", report.prompt(ticket, project, ticket["feedback"], self._asked(ticket)),
                    folder, usd, seconds, self._level(ticket))
        run = self.store.run_started(ticket, agent.name, usd, self.config.limits.usd_per_day, self.clock())
        if run is None:
            why = f"the squad reached its limit of ${self.config.limits.usd_per_day:.2f} in 24 hours"
            self.alert("day", why)
            raise Paused(self.clock() + 3600, why)
        log.info("%s run %d with %s (%s), at most $%.2f", ticket["key"], run, agent.name, task.level, usd)
        try:
            result = agent.run(task, lost)
        except Unavailable:
            self.store.run_ended(run, "not started", 0, self.clock())
            raise
        except Exception as error:
            self.store.run_ended(run, "stopped" if isinstance(error, Stopping) else "fault", None, self.clock())
            raise
        self.store.run_ended(run, result.outcome.value, result.cost_usd, self.clock())
        log.info("%s run %d: %s", ticket["key"], run, result.outcome.value)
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
        self._inspect(ticket, project, repo, commit, tree, result, said)
        self.store.save(ticket, state="test", commit_sha=commit, trees=json.dumps(json.loads(ticket["trees"]) + [tree]),
                        summary=result.text, how_to_try=result.how_to_try,
                        files=report.files_line(repo.changes(base, commit), left_out))

    def _check_base(self, ticket, project, repo, lost) -> None:
        """If the tests already fail without us, say so before spending anything."""
        note = f"base:{project.key}:{ticket['base_sha']}:{project.image}:{project.test}"
        if self.store.note(note):
            return
        check = self._run_tests(ticket, project, repo, ticket["base_sha"], lost)
        if check.code or check.timed_out:
            self.store.save(ticket, feedback=check.output[-4000:])
            raise NeedsPerson(f"the project's tests already fail on {project.base}, before any change")
        self.store.set_note(note, True)

    def _choose_agent(self, ticket):
        refused = json.loads(ticket["refused"])
        willing = [name for name in self.config.builders if name not in refused]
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
        return "standard" if level == "light" and ticket["fixes"] else level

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

    def _shows_a_key(self, text: str) -> bool:
        files = [self.config.jira.token_file, self.config.github.token_file, self.config.github.app_key_file,
                 *(settings.get("key_file") for settings in self.config.agents.values())]
        # The longest line is enough to recognize a key that spans several lines.
        lines = [max(secret(file).splitlines() or [""], key=len) for file in files if file]
        return any(line in text for line in lines if len(line) >= 8)

    # Step 2: the service runs the project's tests

    def _test(self, ticket, project: Project, lost) -> None:
        repo = self._repo(project)
        check = self._run_tests(ticket, project, repo, ticket["commit_sha"], lost)
        if not check.code and not check.timed_out:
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
        with self._files(repo, ticket, ticket["base_sha"]) as folder:
            image = self.sandbox.prepare(project, ticket["base_sha"], folder, lost)
        with self._files(repo, ticket, commit) as folder:
            return self.sandbox.test(image, project, folder, ticket["key"],
                                     self.config.limits.minutes_per_test * 60, lost)

    # Step 3: a pull request

    def _publish(self, ticket, project: Project, lost) -> None:
        branch = f"squad/{ticket['key']}" + (f"-{ticket['round']}" if ticket["round"] > 1 else "")
        self._once(ticket, "push", lambda: None, lambda: self._repo(project).push(ticket["commit_sha"], branch))
        pull = self._once(
            ticket, "pull request", lambda: self.github.find_pull(project.repo, branch),
            lambda: self.github.open_pull(project.repo, branch, project.base,
                                          report.quiet(f"{ticket['key']}: {ticket['title']}")[:250],
                                          report.pull_body(ticket, self.store.spent(ticket),
                                                           self.config.jira.link(ticket["key"]))))
        self.store.save(ticket, state="review", pr_url=pull["url"], pr_number=pull["number"], untold=1)
        log.info("%s ready for review: %s", ticket["key"], pull["url"])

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
        """Make the label and this round's comment match the database."""
        state = {"review": "review", "blocked": "blocked", "merged": "done", "closed": ""}.get(ticket["state"], "working")
        try:
            self.jira.show(ticket["key"], state, remove_ready=state == "working")
            self._write_comment(ticket)
        except Rejected as error:  # keep trying, slowly: the work itself is safe in the database
            raise Unavailable(f"Jira refused the squad's report. {error}") from None
        self.store.save(ticket, untold=0)

    def _write_comment(self, ticket) -> None:
        key, lines = ticket["key"], report.jira_comment(ticket, self.store.spent(ticket), self.jira.ready)
        title = self.jira.title(key, ticket["round"])
        self.store.save(ticket, comment_id=self.jira.put_comment(key, title, lines, ticket["comment_id"]))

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
    """Nothing is wrong with the ticket. It continues by itself at a known time."""

    def __init__(self, until: float, why: str):
        super().__init__(why)
        self.until = until
