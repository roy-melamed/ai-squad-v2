"""What was approved goes to main, and from there to production.

Approving an epic is the person's part, and a single ticket needs nobody. Everything after it happens here, by itself. The release is a pull
request that holds exactly the commit that was tried, so main's own rules and checks still apply.
Work that nobody approved yet never travels along: what builds on it waits for it.
"""

import logging
import os
import subprocess

from .errors import NeedsPerson, Rejected, Unavailable

log = logging.getLogger("squad")

WAIT = 3600             # seconds that GitHub's checks may take, and between two tries after something went wrong
DEPLOY_SECONDS = 1800


class Releases:
    def __init__(self, config, store, github, repo, clock, alert):
        self.config, self.store, self.github, self.repo, self.clock, self.alert = config, store, github, repo, clock, alert

    def look(self) -> None:
        """Take each project's release one step further. Called by one thread only."""
        for project in self.config.projects.values():
            if not project.release:
                continue
            try:
                self._release(project)
                self._deploy(project)
            except (Unavailable, NeedsPerson, Rejected) as error:
                now = self.store.note(f"release:{project.key}") or {}
                if not isinstance(error, Unavailable) or self.clock() - now.get("since", self.clock()) > WAIT:
                    self._stuck(project, now, str(error))
                else:
                    log.info("the release of %s could not go on: %s", project.key, error)
            except Exception as error:
                log.exception("release fault")
                self.alert(f"release:{project.key}", f"the release of {project.key} stopped on a fault in the squad itself: {error!r}")
            for row in self._own(project):
                if row["state"] == "merged" and self.text(row) != self.store.note(f"release told:{row['key']}"):
                    self.store.change(row["key"], "merged", self.clock(), untold=1)

    def text(self, ticket) -> str:
        """Where finished work is on its way to production, in one line. Nothing for a project that doesn't release."""
        project = self.config.projects.get(ticket["project"])
        if not project or not project.release or ticket["epic"] or ticket["state"] != "merged":
            return ""
        done = self._released(ticket)
        if done and done.get("running"):
            return f"in {project.release} and in production. {done['deploy']}"
        if done and project.deploy:
            return f"in {project.release}, but NOT in production yet: {done['deploy']}" if done.get("deploy") \
                else f"in {project.release}. The squad now brings it to production."
        if done:
            return f"in {project.release}. Nothing was deployed, because the squad's settings name no production for this project."
        if waits := self.store.note(f"release waits:{ticket['key']}"):
            return f"not in {project.release} yet. It builds on {waits}, which isn't approved yet and has to go first."
        why = (self.store.note(f"release:{project.key}") or {}).get("why")
        return f"not in {project.release} yet: {why}" if why else f"it goes to {project.release} next."

    # What can go

    def _own(self, project) -> list:
        """Epics, and tickets without one: what a person approves, or what finishes by itself."""
        return [row for row in self.store.tickets() if row["project"] == project.key and not row["epic"]]

    def _released(self, row) -> dict | None:
        done = self.store.note(f"released:{row['key']}")
        return done if done and done["round"] == row["round"] else None

    def _commit(self, row) -> str | None:
        """The commit that was tried and approved. Without a demo, the last one that was merged for it."""
        seen = self.store.note(f"show:{row['key']}")
        if seen and seen["round"] == row["round"]:
            return seen["commit"]
        parts = [part["commit_sha"] for part in self.store.part_of(row["key"]) if part["state"] == "merged" and part["commit_sha"]]
        return parts[-1] if parts else row["commit_sha"]

    def _on_base(self, row) -> set[str]:
        """Every commit that was merged for this work, in earlier rounds too."""
        return {commit for commit in (*(self.store.note(f"on base:{row['key']}") or ()), row["commit_sha"],
                                      *(part["commit_sha"] for part in self.store.part_of(row["key"]))) if commit}

    def _next(self, project, repo) -> dict | None:
        """The newest finished work that builds on nothing unapproved."""
        rows = self._own(project)
        finished = [(row, commit) for row in rows if row["state"] == "merged" and not self._released(row) and (commit := self._commit(row))]
        if not finished:
            return None
        base, main = repo.fetch(), repo.fetch(project.release)
        waiting = [(row["key"], commit) for row in rows if row["state"] != "merged" for commit in self._on_base(row)
                   if repo.has(base, commit) and not repo.has(main, commit)]
        best = None
        for row, commit in finished:
            if repo.has(main, commit):
                self._mark(row)
                continue
            if not repo.has(base, commit):
                raise NeedsPerson(f"the commit of {row['key']} is no longer in {project.base}")
            first = ", ".join(sorted({key for key, other in waiting if repo.has(commit, other)}))
            self.store.set_note(f"release waits:{row['key']}", first or None)
            if not first and (not best or repo.has(commit, best)):
                best = commit
        if not best or best == self.store.note(f"release refused:{project.key}"):
            return None
        head = best if repo.has(best, main) else repo.merge(best, main, f"Bring {project.release} into its next release\n")
        if not head or repo.tree(head) != repo.tree(best):
            raise NeedsPerson(f"{project.release} has changes that {project.base} doesn't have. Bring them into {project.base} first")
        return {"commit": best, "head": head, "branch": f"squad/release-{best[:7]}-{main[:7]}", "since": self.clock()}

    # Into main

    def _release(self, project) -> None:
        name, repo = f"release:{project.key}", self.repo(project)
        now = self.store.note(name) or {}
        if now.get("again", 0) > self.clock():
            return
        if "commit" not in now:
            now = self._next(project, repo)
            if not now:
                return
            self.store.set_note(name, now)  # before anything is written on GitHub, so that a restart goes on with the same
        if "number" not in now:
            repo.push(now["head"], now["branch"])
            pull = self.github.find_pull(project.repo, now["branch"]) or self.github.open_pull(
                project.repo, now["branch"], project.release, *self._words(project, repo, now))
            now["number"] = pull["number"]
            self.store.set_note(name, now)
        pull = self.github.pull(project.repo, now["number"])
        if pull["state"] == "open" and pull["merging"] == "behind":  # somebody changed main meanwhile
            self.github.close_pull(project.repo, now["number"])
            self.store.set_note(name, None)
        elif pull["state"] == "open" and pull["merging"] in ("clean", "has_hooks", "blocked"):
            # GitHub says "blocked" even to those who may merge where others can't. So ask, and it decides.
            try:
                self.github.merge(project.repo, now["number"], now["head"])
            except Rejected as error:
                if error.status not in (405, 409):
                    raise
                if self.clock() - now["since"] > WAIT:
                    raise NeedsPerson(f"GitHub doesn't let it in, see pull request {now['number']}. "
                                      "A check failed or didn't finish, or the squad may not merge there") from None
                return
            self._arrived(project, repo, now)
        elif pull["state"] == "open":
            if self.clock() - now["since"] > WAIT:
                raise NeedsPerson(f"a check on GitHub failed or didn't finish, see pull request {now['number']}")
        elif pull["state"] == "merged":
            self._arrived(project, repo, now)
        else:
            self.store.set_note(f"release refused:{project.key}", now["commit"])
            self.store.set_note(name, {"why": f"its pull request {now['number']} was closed without merging. "
                                              "It goes along with the next approved work"})

    def _arrived(self, project, repo, now: dict) -> None:
        main = repo.fetch(project.release)
        if not repo.has(main, now["commit"]):
            raise Unavailable(f"{project.release} doesn't show the release yet")
        for row in self._own(project):
            if row["state"] == "merged" and not self._released(row) and (commit := self._commit(row)) and repo.has(main, commit):
                self._mark(row)
                log.info("%s is in %s", row["key"], project.release)
        self.store.set_note(f"release:{project.key}", None)

    def _mark(self, row) -> None:
        self.store.set_note(f"released:{row['key']}", {"round": row["round"]})
        self.store.set_note(f"release waits:{row['key']}", None)

    def _words(self, project, repo, now: dict) -> tuple[str, str]:
        rows = [row for row in self._own(project) if row["state"] == "merged" and not self._released(row)
                and (commit := self._commit(row)) and repo.has(now["commit"], commit)]
        return (f"Release {', '.join(row['key'] for row in rows)}"[:200],
                "Finished work goes to " + project.release + ":\n\n"
                + "\n".join(f"- [{row['key']}]({self.config.jira.link(row['key'])}): "
                            + ("approved" if row["approved"] else "tried by the squad, no approval needed") for row in rows)
                + f"\n\nThe files are exactly those that were tried, commit {now['commit']}.")

    def _stuck(self, project, now: dict, why: str) -> None:
        """Say what is wrong, and try again later. A person may have settled it by then."""
        log.warning("the release of %s is stuck: %s", project.key, why)
        self.store.set_note(f"release:{project.key}", now | {"why": why, "again": self.clock() + WAIT})
        self.alert(f"release:{project.key}", f"approved work of {project.key} is not in {project.release} yet: {why}")

    # Into production

    def _deploy(self, project) -> None:
        """Run the owner's own command with the commit that main has, if released work isn't running yet. It may run
        twice, after a crash."""
        name = f"deploy again:{project.key}"
        waiting = [(row, one) for row in self._own(project) if (one := self._released(row)) and not one.get("running")]
        if not project.deploy or not waiting or (self.store.note(name) or 0) > self.clock():
            return
        commit = self.repo(project).fetch(project.release)
        try:
            done = subprocess.run(["sh", "-c", project.deploy], env={**os.environ, "SQUAD_COMMIT": commit},
                                  timeout=DEPLOY_SECONDS, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, errors="replace")
            good, last = not done.returncode, (done.stdout.strip().splitlines() or ["The command said nothing."])[-1][:300]
        except subprocess.TimeoutExpired:
            good, last = False, f"it took more than {DEPLOY_SECONDS // 60} minutes"
        log.info("production of %s: %s", project.key, last)
        for row, one in waiting:
            self.store.set_note(f"released:{row['key']}", one | {"running": good, "deploy": last})
        self.store.set_note(name, None if good else self.clock() + WAIT)
        if not good:
            self.alert(f"deploy:{project.key}", f"{project.key} is in {project.release} but not in production: {last}")
