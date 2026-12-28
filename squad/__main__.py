"""Commands: run, once, watch, status, health, check."""

import argparse
import contextlib
import fcntl
import logging
import signal
import sys
import threading
import time

from . import http
from .agents import connect
from .config import BELONGS, CATEGORIES, load
from .engine import Engine
from .errors import Rejected, Unavailable
from .github import GitHub
from .jira import Jira
from .report import when
from .sandbox import Docker
from .store import Store
from .watch import watch


def build(config, stop) -> Engine:
    docker = Docker(stop, config.data)
    agents = {name: connect(name, config.agents[name], docker) for name in dict.fromkeys((*config.builders, *([config.reviewer.agent] if config.reviewer else [])))}
    return Engine(config, Store(config.data / "squad.db"), Jira(config.jira), GitHub(config.github), docker, agents, stop)


def run(engine: Engine) -> None:
    """Look for work in one thread and do it in the others, until told to stop."""
    def worker():
        while not engine.stop.is_set():
            try:
                if engine.work():
                    continue
            except Exception:
                logging.getLogger("squad").exception("worker fault")
                engine.stop.wait(60)
            engine.stop.wait(5)

    engine.store.set_note("sign_of_life", None)  # say at once that we are back
    def releaser():  # apart from the rest, because bringing something to production can take a while
        while not engine.stop.is_set():
            try:
                engine.releases.look()
            except Exception:
                logging.getLogger("squad").exception("release fault")
            engine.stop.wait(engine.config.poll_seconds)

    threads = [threading.Thread(target=worker) for _ in range(engine.config.workers)] + [threading.Thread(target=releaser)]
    for thread in threads:
        thread.start()
    while not engine.stop.is_set():
        try:
            engine.poll()
            engine.sign_of_life()
        except Exception:
            logging.getLogger("squad").exception("poll fault")
        engine.stop.wait(engine.config.poll_seconds)
    for thread in threads:
        thread.join()
    engine.sign_of_life(running=False)


@contextlib.contextmanager
def only_one(engine: Engine):
    """One working process per data folder. The lock goes away with the process, however it ends."""
    with open(engine.config.data / "squad.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(f"another squad is already working with {engine.config.data}")
        with contextlib.suppress(Unavailable):
            engine.sandbox.clear()
        engine.store.look_again()
        engine.feed.write(kind="squad", text="started")
        try:
            yield
        finally:
            engine.feed.write(kind="squad", text="stopped")


def status(engine: Engine) -> None:
    for t in engine.store.tickets():
        spent = engine.store.spent(t)
        waits = f"  waits until {when(t['wait_until'])}" if t["wait_until"] > time.time() else \
            "  waits for room in the limit for 24 hours" if t["needs_usd"] else ""
        print(f"{t['key']:<10} {t['state']:<8} ${spent['usd']:.2f}  {t['pr_url'] or t['reason'] or ''}{waits}")


def health(engine: Engine, max_age: int) -> int:
    """For an outside check: exit code 1 if the service has gone quiet."""
    age = time.time() - (engine.store.note("last_poll") or 0)
    print(f"last look {age:.0f} s ago")
    return int(age > max_age)


def check(engine: Engine) -> int:
    """Try every connection. Starts no agent and changes nothing."""
    config, bad = engine.config, 0
    docker = engine.sandbox._docker
    looks = {"Docker": lambda: docker("version", must=True), "Jira sign-in": engine.jira.sign_in,
             "Jira search": lambda: engine.jira.handed(config.projects)}
    places = list(config.projects)
    if ticket := config.jira.status_ticket:
        looks[f"status ticket {ticket}"] = lambda: engine.jira.find_comment(ticket, "")
        places += {ticket.rsplit("-", 1)[0]} - set(places)
    doubts = {f"Jira writing {project}": lambda p=project: engine.jira.can_write(
        p, bool(p in config.projects and config.projects[p].demo)) for project in places}
    for name in engine.agents:
        agent = engine.agents[name]
        if image := getattr(agent, "image", None):
            looks[f"image {image}"] = lambda i=image: docker("image", "inspect", i, must=True)
        if look := getattr(agent, "check_key", None):
            doubts[f"{name}'s key file (its form only, the key is not tried)"] = look
    for project in config.projects.values():
        looks[f"GitHub {project.repo}"] = lambda p=project: engine._repo(p).fetch()
        if project.agent_review:
            looks[f"reviewing bot {project.repo}"] = lambda p=project: engine.reviewer.key(p.repo)
        if project.demo:
            looks[f"image {config.browser_image}"] = lambda: docker("image", "inspect", config.browser_image, must=True)
        doubts[f"board {project.key}"] = lambda p=project: board(engine, p)
    for name, look in (looks | doubts).items():
        try:
            answer = look()
            doubt = answer if name in doubts else ""  # the other looks answer with what they found
            print(f"UNSURE  {name}: {doubt}" if doubt else f"ok      {name}")
        except (Unavailable, Rejected, OSError) as error:
            bad += 1
            print(f"FAILED  {name}: {error}")
    if not bad:
        first = [hit.key for hit in engine.jira.handed(config.projects) if engine.board.would_start(hit)]
        print(f"        starts first: {', '.join(first) or 'nothing, no ticket was handed over'}")
    return int(bad > 0)


def board(engine: Engine, project) -> str:
    """What is missing or in the wrong category for tickets to move by themselves here. Nothing, if all is well."""
    there = engine.jira.statuses(project.key)
    missing = [role for role in ("todo", "working", "review", "done") if not project.pick(role, there)]
    if not project.pick("approved", there):
        missing.append("approved (until then, you approve by merging the pull request)")
    doubts = [f"it has {', '.join(there)}, but no status for {', '.join(missing)}"] if missing else []
    for role, category in BELONGS.items():
        name = project.pick(role, there)
        if name and there[name] != category:
            doubts.append(f"{name} is in Jira's category {CATEGORIES.get(there[name], there[name])} and belongs in {CATEGORIES[category]}")
    return "; ".join(doubts)


def main() -> int:
    parser = argparse.ArgumentParser(prog="squad", description="Turns Jira tickets into tested pull requests.")
    parser.add_argument("command", choices=["run", "once", "watch", "status", "health", "check"])
    parser.add_argument("--config", default="squad.toml")
    parser.add_argument("--max-age", type=int, default=600, help="for health: seconds without a look at Jira")
    options = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stop = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: stop.set())
    config = load(options.config)
    if options.command == "watch":  # needs only the feed: no key, no database and no Docker
        return watch(config.data, stop)
    engine = build(config, stop)
    if options.command == "health":
        return health(engine, options.max_age)
    if options.command == "check":
        return check(engine)
    if options.command == "status":
        status(engine)
    else:
        with only_one(engine):
            if options.command == "run":
                run(engine)
            else:
                engine.board.quiet = 0  # someone started this by hand, so there is nothing to wait for
                engine.poll()
                while not stop.is_set() and engine.work():
                    pass
                engine.releases.look()
    return 0


if __name__ == "__main__":
    sys.exit(main())
