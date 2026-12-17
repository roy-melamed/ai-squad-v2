"""One bounded scheduler and independent readback commands for isolated projects."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys
import time

from .v2.fixture import Project, initialize
from .v2.pilot import run_pilot


def parser():
    p = argparse.ArgumentParser(description="AI Squad V2 · isolated pilot only")
    p.add_argument("--root", type=Path, default=Path.cwd())
    p.add_argument("version", choices=["v2"])
    cmds = p.add_subparsers(dest="action", required=True)
    init = cmds.add_parser("init", help="create a synthetic last-seat project and approval")
    init.add_argument("--project", required=True)
    init.add_argument("--correct", action="store_true")
    cmds.add_parser("pilot", help="measure matched Board and V2 runs")
    compare = cmds.add_parser("inventory", help="read a legacy queue without dispatching")
    compare.add_argument("queue", nargs="+", type=Path)
    loop = cmds.add_parser("serve", help="one bounded scheduler for several isolated projects")
    loop.add_argument("--config", action="append", type=Path, required=True)
    loop.add_argument("--cycles", type=int, default=1)
    loop.add_argument("--interval", type=int, default=10)
    for name in ("scan", "evidence", "watch", "replay", "board", "reply", "lesson"):
        cmd = cmds.add_parser(name)
        cmd.add_argument("--config", type=Path)
        if name in ("evidence", "reply"):
            cmd.add_argument("--outcome", required=True)
        if name == "reply":
            cmd.add_argument("--revision", required=True)
            cmd.add_argument("--question", required=True)
            cmd.add_argument("--decision", choices=["accept", "reject", "proceed", "pause", "resume"],
                             required=True)
        if name == "watch":
            cmd.add_argument("--max-age", type=int, default=60)
        if name == "replay":
            cmd.add_argument("--scan", required=True)
        if name == "lesson":
            cmd.add_argument("--id", required=True)
    return p


def run(args):
    if args.action == "init":
        return initialize(args.root, args.project, args.correct)
    if args.action == "pilot":
        return run_pilot()
    if args.action == "inventory":
        from .v2.handoff import inspect_queue
        return {"inventories": [inspect_queue(path) for path in args.queue]}
    if args.action == "serve":
        from .v2.broker import run_cycle
        if not 1 <= args.cycles <= 1000 or not 1 <= args.interval <= 3600:
            raise ValueError("invalid cycle count or interval")
        projects = {p.project: p for p in map(Project, args.config)}
        if len(projects) != len(args.config):
            raise ValueError("one configuration per project")
        errors = []
        for i in range(args.cycles):
            if i:
                time.sleep(args.interval)
            step = run_cycle(args.root / ".squad-broker", list(projects),
                             lambda key: projects[key].scan())
            if step["busy"] or step["errors"]:
                errors.append(step["errors"] or "scheduler busy")
            print(json.dumps(step, sort_keys=True), flush=True)
        return {"cycles": args.cycles, "errors": errors}
    project = Project(args.config or args.root / ".squad-v2/config.json")
    if args.action == "scan":
        return project.scan()
    if args.action == "replay":
        return project.store.replay(args.scan)
    if args.action == "watch":
        return {"alert": project.store.watch(time.time, args.max_age)}
    if args.action == "board":
        return project.tracker().snapshot()
    if args.action == "lesson":
        return project.archive.get(args.id)
    if args.action == "evidence":
        return project.store.evidence(args.outcome)
    if args.action == "reply":
        event = project.tracker().reply(args.outcome, args.decision, author=project.config["human"],
                                        revision=args.revision, question=args.question)
        if event.get("verified") is not True:
            raise ValueError("fixture rejected the response")
        return event


def main():
    try:
        result = run(parser().parse_args())
        print(json.dumps(result, sort_keys=True, indent=2, allow_nan=False))
        if result.get("passed") is False or result.get("errors") or result.get("alert"):
            return 1
        return 0
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
