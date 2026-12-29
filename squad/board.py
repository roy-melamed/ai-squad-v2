"""The Jira board: which tickets were handed to the squad, and where they go as the work moves on.

People use the board as they would with a colleague. They assign a ticket to
the squad's account, and it comes back assigned to them when it needs them:

    to do, assigned to the squad           -> work starts
    a question, or something went wrong    -> assigned back, stays where it is
    ready                                  -> moved to review, assigned back
    moved to approved, assigned to us      -> approved
    assigned to us with a comment          -> another round, with that comment

An epic with tickets in it is one piece of work: its tickets are built one after
the other on one branch, and only the epic comes back for review.

With agent_review on, a person is asked only about epics, and tickets labelled squad-ask. An agent reviews each
ticket's pull request and the squad merges it. An epic comes back when all of
it is merged, with the evidence, and moving it to approved finishes it.

In a project with a demo, a ticket of its own comes back that way too. Both come only
if there is something to show for it: pictures, or API calls with their real answers. The rest finishes by itself.
"""

import logging

from .config import Project
from .errors import Rejected, Unavailable
from .jira import Hit, Place, Ticket
from .store import ACTIVE

log = logging.getLogger("squad")

QUIET = 120  # seconds a ticket must be left alone first, so we don't start while someone is still writing it


class Board:
    def __init__(self, config, store, jira, github, clock, alert):
        self.config, self.store, self.jira, self.github = config, store, jira, github
        self.clock, self.alert, self.quiet = clock, alert, QUIET

    # What was handed over

    def consider(self, hit: Hit) -> None:
        """Look at one ticket from the search and do what its owner asks for, if anything."""
        key, row, project = hit.key, self.store.ticket(hit.key), self._project(hit.key)
        state = row["state"] if row else None
        if state in ACTIVE or state in ("epic", "merging") or key == self.config.jira.status_ticket:
            return
        waits = state in ("review", "blocked")  # for a person
        if not hit.labelled:
            if not waits and not project.is_("todo", hit.status) or not self._settled(hit, project, state):
                return
        found = self.jira.read(key, row["mark"] if row else 0, again=state == "merged" and project.agent_review)
        if not found or not found.labelled and not waits and not project.is_("todo", found.status):
            return self._seen(hit)
        above = self.store.ticket(found.parent) if found.parent else None
        above = above if above and above["state"] == "epic" else None
        if state == "review" and self._reviewed(found, row, project):
            return
        if found.problem:
            if found.labelled or found.trusted:  # someone is waiting for it
                self.alert(f"not started:{key}", f"{key} was not started: {found.problem}")
            else:
                log.info("%s was not started: %s", key, found.problem)
            return self._seen(hit)
        if above and state != "blocked" and not (state == "merged" and project.agent_review):  # its turn comes with the epic
            return self._seen(hit)
        epic = self.store.ticket(row["epic"]) if row and row["epic"] and project.agent_review else None
        if epic and epic["state"] == "show":
            return  # it is being tried just now. Its turn comes right after
        if epic and epic["state"] == "review" and not epic["pr_number"]:  # so the epic isn't ready for its person after all
            if not self.store.change(epic["key"], "review", self.clock(), state="epic", handed=None, untold=1):
                return
            above = epic
        if state == "blocked" and self._try_again(found, row):
            return
        self._start(found, row, project, above["key"] if above else None)

    def _try_again(self, found: Ticket, row) -> bool:
        """Merged work that failed in the browser came back without a word about it: only try it again."""
        shown = self.store.note(f"show:{found.key}")
        if not shown or shown["round"] != row["round"] or found.said > int(row["comment_id"] or 0) or found.edited > row["mark"]:
            return False
        if self.store.change(found.key, "blocked", self.clock(), state="show", reason=None, handed=None, stands=None,
                             mark=found.last, untold=1):
            self.store.set_note(f"show:{found.key}", None)
        return True

    def would_start(self, hit: Hit) -> bool:
        """Whether this ticket starts work as soon as the squad runs. Changes nothing."""
        row, project = self.store.ticket(hit.key), self._project(hit.key)
        if row and row["state"] not in ("merged", "closed") or hit.key == self.config.jira.status_ticket \
                or not hit.labelled and not project.is_("todo", hit.status):
            return False
        found = self.jira.read(hit.key, row["mark"] if row else 0)
        return bool(found and not found.problem)

    def _settled(self, hit: Hit, project, state) -> bool:
        """True once a ticket has been left alone for a moment. An approval needs no wait: nothing more can follow."""
        seen = self.store.note(f"seen:{hit.key}")
        if not seen or seen["updated"] != hit.updated:
            seen = {"updated": hit.updated, "at": self.clock(), "done": False}
            self.store.set_note(f"seen:{hit.key}", seen)
        if seen["done"]:
            return False
        return self.clock() - seen["at"] >= self.quiet or state == "review" and project.is_("approved", hit.status)

    def _seen(self, hit: Hit) -> None:
        """Nothing for us here, so don't read it again until it changes."""
        if not hit.labelled:
            self.store.set_note(f"seen:{hit.key}", {"updated": hit.updated, "at": self.clock(), "done": True})

    def _start(self, found: Ticket, row, project, epic: str | None) -> None:
        key, state, body, go_on = found.key, "build", found.body, False
        if row and row["pr_number"] and row["state"] in ("review", "blocked"):
            go_on = self.github.pull(project.repo, row["pr_number"])["state"] == "open"
        epic = None if go_on and not project.agent_review else epic
        if found.is_epic:
            children = [] if go_on else self.jira.children(key)
            if project.agent_review and row and not any(self._to_do(hit, key, project) for hit in children):
                children = []  # a comment on work that is all merged is one more piece of work
            state = "epic" if children else "build"
            self.store.set_note(f"epic:{key}", {"by": found.by, "at": found.at, "about": f"{found.title}\n{body}"})
        self.store.set_note(f"level:{key}", found.level)
        self.store.set_note(f"ask:{key}", found.ask)
        if self.store.start_round(key, project.key, found.title, body, self.clock(), state, found.by, found.last, epic, go_on):
            log.info("%s picked up%s", key, " with its tickets" if state == "epic" else "")

    # What a person said about finished work

    def _reviewed(self, found: Ticket, row, project) -> bool:
        """A ticket in review came back. True if that is dealt with, False to start another round."""
        key = found.key
        if row["epic"]:
            self._give_back(found, row, f"This ticket is part of {row['epic']}. Please approve or comment there.")
            return True
        evidence = not row["pr_number"]  # an epic whose work is all merged
        if not evidence and self.github.pull(project.repo, row["pr_number"])["state"] != "open":
            return True  # merged or closed by now, which is noticed separately
        number, who = found.moved
        if project.is_("approved", found.status) and found.trusted and number > row["mark"] and who in self.config.jira.allowed:
            if self.store.change(key, "review", self.clock(), state="merged" if evidence else "review",
                                 approved=self.clock(), stands=found.status,
                                 reason=None, mark=found.last, untold=1):
                log.info("%s approved", key)
            return True
        if found.labelled or not found.trusted or found.edited > row["mark"] or found.said > int(row["comment_id"] or 0):
            return False
        self._give_back(found, row, "This came back without an approval and without a comment, so nothing was done. "
                                    + (self.evidence_step("Approved") if evidence else
                                       self.next_step(project, "Approved" if project.merge_on_approval else None)))
        return True

    def accepted(self, epic) -> None:
        """See whether a person approved an epic's evidence. Moving it is enough, nobody has to assign it."""
        key, project = epic["key"], self._project(epic["key"])
        status = self.jira.place(key).status
        if not project.is_("approved", status) and not project.is_("done", status):
            return
        number, who, last = self.jira.last_move(key)
        if number > epic["mark"] and who in self.config.jira.allowed and self.store.change(
                key, "review", self.clock(), state="merged", approved=self.clock(), stands=status, mark=last, untold=1):
            log.info("%s approved", key)

    def _give_back(self, found: Ticket, row, text: str) -> None:
        # The mark goes first. If a write fails, we stay silent rather than say it again every minute.
        if self.store.change(found.key, row["state"], self.clock(), mark=found.last):
            self.jira.add_comment(found.key, "AI squad", [text])
            self._write(found.key, "assign", lambda: self.jira.assign(found.key, self._person(row)))

    def next_step(self, project, approved: str | None) -> str:
        """What a person can do with finished work, in one line."""
        good = f"move it to {approved} and assign it to {self.jira.name}. The squad then merges it into {project.base}" \
            if project.merge_on_approval and approved else "merge the pull request, and the squad finishes the ticket"
        return f"If it's good, {good}. To change something, write it in a comment and assign it to {self.jira.name}."

    def evidence_step(self, approved: str | None) -> str:
        return (f"If it's good, move it to {approved or 'Done'}. To change something, write it in a comment and "
                f"assign it to {self.jira.name}.")

    # An epic and its tickets

    def lead(self, epic) -> None:
        """Start an epic's next ticket, or finish the epic when all of them are ready."""
        key, project, given = epic["key"], self._project(epic["key"]), self.store.note(f"epic:{epic['key']}")
        lines, following, busy, ready, over, others = [], None, False, [], False, []
        for hit in self.jira.children(key):
            row = self.store.ticket(hit.key)
            state = row["state"] if row and row["epic"] == key else None
            if state == "blocked" and project.agent_review and not self._unfinished(hit, project):
                over = True  # a person settled it
                others.append(f"{hit.key} ({hit.status})")
            elif state in ACTIVE or state == "blocked":
                busy = True
                lines.append(f"{hit.key}: {'needs you' if state == 'blocked' else 'in work'}")
            elif state == "merging":
                busy = True
                lines.append(f"{hit.key}: approved by the reviewing agent, about to be merged")
            elif state == "merged" and project.agent_review and project.is_("todo", hit.status) and hit.status != row["stands"]:
                busy = True
                lines.append(f"{hit.key}: was merged and then moved back to {hit.status}. It starts again once it is assigned "
                             f"to {self.jira.name}")
            elif state == "merged" and project.agent_review:
                over = True
                lines.append(f"{hit.key}: merged")
            elif state == "review":
                ready.append(row)
                lines.append(f"{hit.key}: ready")
            elif project.is_("todo", hit.status) and (not row or row["state"] == "closed"):
                following = following or hit
                lines.append(f"{hit.key}: waits for its turn")
            elif not hit.over and not project.is_("done", hit.status) and not project.is_("dropped", hit.status):
                busy = True
                lines.append(f"{hit.key}: not with the squad, it is in {hit.status}")
            elif not project.is_("dropped", hit.status):
                over = True
                others.append(f"{hit.key} ({hit.status})")
        if following and not busy:
            found = self.jira.read(following.key, given=(given["by"], given["at"]))
            if found.problem:
                self.alert(f"not started:{found.key}", f"{found.key} was not started: {found.problem}")
                lines.append(f"{found.key} was not started: {found.problem}")
            else:
                body = f"{found.body}\n\nThis ticket is one part of a larger piece of work. For context only:\n{given['about']}"
                self.store.set_note(f"level:{found.key}", found.level)
                self.store.start_round(found.key, project.key, found.title, body, self.clock(),
                                       person=epic["person"], mark=found.last, epic=key)
                log.info("%s picked up for %s", found.key, key)
        elif project.agent_review and over and not ready and not busy:
            self.store.change(key, "epic", self.clock(), state="show" if project.demo else "review", summary=None, untold=1,
                              reason=", ".join(others) or None)
            log.info("%s is all merged%s", key, "" if project.demo else " and waits for a person")
            return
        elif ready and not busy:
            ready.sort(key=lambda row: row["created"])
            top = ready[-1]
            self.store.change(
                key, "epic", self.clock(), state="publish", untold=0, base_sha=ready[0]["root_sha"], root_sha=ready[0]["root_sha"],
                commit_sha=top["commit_sha"], tests=top["tests"], files="\n".join(f"{row['key']}: {row['files']}" for row in ready),
                summary="\n".join(f"{row['key']} {row['title']}: {row['summary']}" for row in ready),
                how_to_try="\n".join(f"{row['key']}: {row['how_to_try'] or 'the agent gave no steps'}" for row in ready))
            return
        text = "\n".join(lines) or "None of its tickets is waiting to be done, so there is nothing to start."
        if text != epic["summary"]:
            self.store.change(key, "epic", self.clock(), summary=text, untold=1)

    def _to_do(self, hit: Hit, epic: str, project) -> bool:
        """Whether an epic still has to wait for this ticket. What is merged is finished, unless a person moved it back."""
        row = self.store.ticket(hit.key)
        merged = row and row["epic"] == epic and row["state"] == "merged" and not project.is_("todo", hit.status)
        return not merged and self._unfinished(hit, project)

    @staticmethod
    def _unfinished(hit: Hit, project) -> bool:
        return not hit.over and not project.is_("done", hit.status) and not project.is_("dropped", hit.status)

    # Moving things

    def look(self, ticket) -> tuple[Place, str | None, str | None]:
        """Where the ticket is, where it should go, and this project's word for approved, if it has one.

        A ticket that a person moved during a round stays where they put it. Only a new round, which
        they asked for, and a merge, which is a fact, move it from there.
        """
        state, project, part = ticket["state"], self._project(ticket["key"]), ticket["epic"]
        place, first = self.jira.place(ticket["key"]), ticket["stands"] is None
        there = [place.status, *place.moves]
        role = "working" if state in ACTIVE or state == "epic" else \
            {"review": "ready" if part else "review", "merged": "done", "closed": "todo"}.get(state)
        if state in ("check", "merging", "show"):
            role = "ready"
        if state == "review" and ticket["approved"]:
            role = None  # it stays where the person put it, until it is merged
        target = project.pick(role, there) if role else None
        if role and not target:
            log.warning("%s stays in %s: the project has no status for %s", ticket["key"], place.status, role)
        if state == "merged":
            if (place.over or project.is_("done", place.status)) and not project.is_("approved", place.status):
                target = place.status
            if (self.store.note(f"released:{ticket['key']}") or {}).get("running"):
                target = project.pick("released", there) or target
        elif not first and place.status not in (ticket["stands"], target):
            target = None
        return place, target, project.pick("approved", there)

    def put(self, ticket, place: Place, target: str | None):
        """Move the ticket and hand it to whoever is next. What Jira refuses is reported and never stops the work."""
        key, state = ticket["key"], ticket["state"]
        first = ticket["stands"] is None
        if first and (state in ACTIVE or state == "epic") and place.person != self.jira.me:
            self._write(key, "assign", lambda: self.jira.assign(key, self.jira.me))
        now = place.status
        if target and target != now and self._write(
                key, f"move to {target}", lambda: self.jira.move(key, place.moves[target])):
            now = target
        if first or now == target:
            ticket = self.store.save(ticket, stands=now)
        if state == "blocked" or state in ("review", "closed") and not ticket["epic"] and not ticket["approved"]:
            ticket = self._hand_over(ticket)
        return ticket

    def _hand_over(self, ticket):
        """Give the ticket to its person, once. If we died just after that, they may have answered already."""
        what = f"{ticket['round']} {ticket['state']}"
        last, touched = self.jira.last_change(ticket["key"], ticket["mark"])
        if ticket["handed"] == what and touched:
            return ticket
        ticket = self.store.save(ticket, mark=last, handed=what)
        self._write(ticket["key"], "assign", lambda: self.jira.assign(ticket["key"], self._person(ticket)))
        return ticket

    def _write(self, key: str, what: str, do) -> bool:
        """Jira may not allow this one thing. That is worth a message, and no reason to stop."""
        try:
            do()
            return True
        except (Rejected, Unavailable) as error:
            if isinstance(error, Unavailable) and error.status not in (401, 403):
                raise
            self.alert(f"board:{key}", f"Jira refused to {what} {key}: {error}")
            return False

    def _person(self, row) -> str:
        return row["person"] or self.config.jira.allowed[0]

    def _project(self, key: str):
        name = key.rsplit("-", 1)[0]
        return self.config.projects.get(name) or Project(name, "", "", "")  # taken out of the settings since
