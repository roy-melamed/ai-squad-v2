"""V2-03/05/10. Matched local runs of the V1 Board worker queue and V2 scans."""

import ast
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from inspect import getsource
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Lock
from time import perf_counter_ns

from .._baseline.board import Board, initialize
from .core import Store, make_config, scan_once


def _racy(seats, start, lock):
    available = seats[0] > 0
    start.wait()  # both callers have checked the last seat
    with lock:
        if available:
            seats[0] -= 1
        return available


def _atomic(seats, start, lock):
    start.wait()
    with lock:
        if seats[0] <= 0:
            return False
        seats[0] -= 1
        return True


# Pin executable fixture source to its implementation. Never execute arbitrary files.
BROKEN = getsource(_racy).encode()
CORRECT = getsource(_atomic).encode()
EXPECTED = "Of two simultaneous requests for one remaining seat, grant one and leave zero."
LIMIT = 32


def _experiment(source):
    reserve = {BROKEN: _racy, CORRECT: _atomic}[source]
    seats, start, lock = [1], Barrier(2, timeout=5), Lock()
    with ThreadPoolExecutor(2) as pool:
        requests = [pool.submit(reserve, seats, start, lock) for _ in range(2)]
        granted = sum(request.result() for request in requests)
    return {"granted": granted, "remaining": seats[0]}


def _review(source):
    """Check the two fixture implementations for a guard and decrement under one lock."""
    section = ast.parse(source).body[0].body[-1]
    return (isinstance(section, ast.With) and ast.unparse(section.items[0].context_expr) == "lock"
            and isinstance(section.body[0], ast.If)
            and ast.unparse(section.body[0].test) == "seats[0] <= 0"
            and ast.unparse(section.body[1]) == "seats[0] -= 1")


def _digest(data):
    return sha256(data).hexdigest()


class _Trial:
    """Identical workers, persisted results and lost-response fault for each arm."""

    def __init__(self, root, source):
        self.root = root
        self.source = root / "booking.py"
        self.source.write_bytes(source)
        self.inputs = dict(initial_revision=self.head(), evidence=[], expected=EXPECTED,
                           seeded_defects=["double booking"] if source == BROKEN else [],
                           gates=["checks"] + (["protected-integration"] if source == BROKEN else []),
                           seats=1, requests=2, budget=0, max_actions=LIMIT, lose_reply="check")
        (root / "PRD.md").write_text(json.dumps(self.inputs, sort_keys=True), encoding="utf8")
        self.prd = _digest((root / "PRD.md").read_bytes())
        self.frozen = root / "frozen.py"
        self.actions = []
        self.lost = self.recovered = None
        self.nudges = []
        self.decisions = []
        self.changes = 0

    def head(self):
        return _digest(self.source.read_bytes())

    def capabilities(self):
        return {"developer": ["check", "repair"], "reviewer": ["review"], "verifier": ["retest"]}

    def send(self, reservation, packet):
        key, action = reservation["id"], reservation["action"]
        path = self.root / (_digest(key.encode()) + ".json")
        if (path.exists() or len(self.actions) >= LIMIT or reservation["revision"] != self.head()
                or packet["expected"] != EXPECTED or packet["prd_sha256"] != self.prd):
            raise ValueError("duplicate, over budget or mismatched pilot task")
        if action == "repair":
            if not self.actions or self.actions[-1]["status"] != "fail":
                raise ValueError("repair requires a failing check")
            self.source.write_bytes(CORRECT)
            self.changes += 1
        source = self.source.read_bytes()
        if action == "plan":
            result = {"criterion": packet["expected"], "prd": self.prd}
            passed = packet["prd_sha256"] == self.prd
        elif action == "design":
            result = {"test": "Barrier before writes", "repair": "Guard reads and writes together"}
            passed = packet["prd_sha256"] == self.prd
        elif action == "review":
            check = self.actions[-1]
            result = {"guard_and_decrement_locked": _review(source)}
            passed = (result["guard_and_decrement_locked"] and check["candidate"] == self.head()
                      and check["action"] in ("check", "repair") and check["status"] == "pass"
                      and check["worker"] != reservation["worker"])
            if passed:
                # Local integration fixture. Only a checked, reviewed revision enters once.
                with self.frozen.open("xb") as frozen:
                    frozen.write(source)
                self.frozen.chmod(0o400)
        elif action in ("check", "repair", "retest"):
            tested = self.frozen.read_bytes() if action == "retest" else source
            if tested != source:
                raise ValueError("candidate differs from review")
            result = _experiment(tested)
            passed = result == {"granted": 1, "remaining": 0}
        else:
            raise ValueError("unknown pilot operation")
        candidate = self.head()
        evidence = f"fixture://{candidate}/{action}/{_digest(json.dumps(result).encode())}"
        receipt = dict(reservation, status="pass" if passed else "fail", candidate=candidate,
                       native_id=key, evidence=evidence, result=result)
        if passed and action in ("check", "repair", "retest"):
            receipt["proofs"] = {"checks": evidence}
            if action == "retest":
                receipt["proofs"]["protected-integration"] = self.actions[-1]["evidence"]
        path.write_text(json.dumps(receipt), encoding="utf8")
        self.actions.append({k: v for k, v in receipt.items() if k != "packet"})
        if action == self.inputs["lose_reply"] and self.lost is None:
            self.lost = key
            return None
        return receipt

    def readback(self, reservation):
        key = reservation["id"]
        path = self.root / (_digest(key.encode()) + ".json")
        receipt = json.loads(path.read_text(encoding="utf8"))
        if any(receipt.get(k) != v for k, v in reservation.items()):
            raise ValueError("receipt does not match the active reservation")
        if key == self.lost:
            self.recovered = key
        return receipt


def _baseline(trial):
    initialize(trial.root)
    board = Board(trial.root)
    try:
        board.approve_prd(trial.prd, "I approve the PRD")  # simulated in this temporary board
        trial.decisions.append("prd")
        board.add("seat", EXPECTED)
        for _ in range(LIMIT):
            packet = board.claim("seat")
            if not packet:
                break
            phase, job = packet["phase"], packet["job"]
            action = {"build": "check", "test": "retest"}.get(phase, phase)
            if phase == "build" and packet["history"][-1]["detail"].get("outcome") == "changes":
                action = "repair"
            task = dict(id=job, worker=packet["role"], action=action,
                        revision=packet["revision"] or trial.head())
            receipt = trial.send(task, dict(packet, expected=packet["brief"]))
            if receipt is None:
                # The V1 Board leaves a claim active. Simulate an operator looking
                # up its durable result and submitting it through Board.report.
                if board.claim("seat") is not None or board.item("seat")["active"] != job:
                    raise ValueError("V1 did not retain the uncertain claim")
                receipt = trial.readback(task)
                trial.nudges.append(job)
            head = receipt["candidate"] if phase in ("build", "review", "test") else None
            outcome = "pass" if receipt["status"] == "pass" else "changes"
            item = board.report(job, outcome, receipt["evidence"], head)
            if item["phase"] in ("scope", "accept"):
                trial.decisions.append(item["phase"])
                item = board.decide("seat", "approve", "Fixture decision", head)
                if item["phase"] == "closed":
                    break
        item = board.item("seat")
        return dict(accepted=item["phase"] == "closed" and item["revision"] == trial.head(),
                    simulated_cost=0, billable_usage=0, scans=[])
    finally:
        board.db.close()


class _Proposals:
    def propose(self, context, limit):
        information = {
            "check": "Measure two simultaneous reservations",
            "repair": "Guard the seat count and rerun the failing check",
            "review": "Inspect the critical section on the submitted revision",
            "retest": "Verify the frozen candidate independently",
        }
        return [dict(id=gap["action"], outcome="seat", criterion="seat-limit",
                     action=gap["action"], information=information[gap["action"]],
                     cost=0, stop="One attempt", revision=gap["revision"])
                for gap in context["gaps"][:limit]]


class _Tracker:
    def __init__(self, root):
        self.paths = {kind: root / (kind + ".json") for kind in ("board", "card")}
        self.events = []
        self.updates = []

    def capabilities(self):
        return list(self.paths)

    def read(self, cursor):
        return dict(events=self.events[int(cursor or 0):], cursor=str(len(self.events)), complete=True)

    def apply(self, reservation, intent):
        self.paths[intent["kind"]].write_text(json.dumps(intent), encoding="utf8")
        receipt = self.readback(reservation)
        if intent["kind"] == "card":
            self.updates.append(receipt["observed"])
        return receipt

    def readback(self, reservation):
        kind = reservation["packet"]["kind"]
        return dict(reservation, native_id=reservation["id"], evidence=f"fixture://{kind}/seat",
                    status="pass", observed=json.loads(self.paths[kind].read_text(encoding="utf8")))


def _v2(trial):
    config = make_config(project="pilot")
    config["identity"]["root"] = str(trial.root)
    config["revision"] = config["approval"]["revision"] = trial.prd
    config["capacity"].update(max_actions=LIMIT, budget=0)
    outcome = config["outcomes"][0]
    outcome["revision"] = trial.head()
    outcome["criteria"][0].update(expected=EXPECTED, gates=trial.inputs["gates"])
    store = Store(trial.root / "v2.sqlite", config["project"])
    tracker = _Tracker(trial.root)
    trial.decisions.append("prd")
    scans = []
    for tick in range(LIMIT):
        report = scan_once(config, store, trial, _Proposals(), tracker, lambda: 100 + tick)
        scans.append({key: report[key] for key in (
            "scan_id", "time", "sent", "reconciled", "held", "errors", "model_calls",
            "simulated_cost", "billable_usage", "digest",
        )})
        state = report["outcomes"]["seat"]
        if state["accepted"] or report["errors"]:
            break
        card = tracker.updates[-1] if tracker.updates else {}
        if (not tracker.events and state["verified"] and card.get("status") == "acceptance"
                and card["revision"] == trial.head() and card["last_result"] == trial.actions[-1]["evidence"]):
            tracker.events.append(dict(id="reply", kind="decision", project=config["project"],
                                       outcome="seat", question=card["question"]["id"],
                                       author=config["human"], verified=True,
                                       revision=trial.head(), decision="accept"))
            trial.decisions.append("accept")
    proof = store.evidence("seat")
    criterion = proof["criteria"]["seat-limit"]
    history = [{k: v for k, v in receipt.items() if k != "packet"} for receipt in criterion["history"]]
    accepted = (proof["accepted"] and proof["revision"] == trial.head() and state["verified"]
                and state["accepted"] and state["revision"] == trial.head()
                and criterion["next"] == "passed" and history == trial.actions
                and proof["decisions"] == tracker.events and len(tracker.events) == 1
                and tracker.updates[-1]["status"] == "accepted"
                and tracker.updates[-1]["revision"] == trial.head()
                and tracker.updates[-1]["last_result"] == trial.actions[-1]["evidence"]
                and trial.lost in scans[0]["held"]
                and any(trial.lost in scan["reconciled"] for scan in scans[1:])
                and not any(scan["errors"] for scan in scans))
    return dict(accepted=accepted, scans=scans, cards=tracker.updates,
                simulated_cost=sum(scan["simulated_cost"] for scan in scans),
                billable_usage=sum(scan["billable_usage"] for scan in scans))


def _bytes(root):
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


def _measure(arm, source):
    with TemporaryDirectory() as directory:
        trial = _Trial(Path(directory), source)
        before = _bytes(trial.root)
        start = perf_counter_ns()
        result = arm(trial)
        final = _experiment(trial.source.read_bytes())
        elapsed = perf_counter_ns() - start
        after = _bytes(trial.root)
        actions = trial.actions
        detected = any(a["action"] == "check" and a["status"] == "fail"
                       and a["result"]["granted"] == 2 for a in actions)
        verified = final == {"granted": 1, "remaining": 0}
        missed = (source == BROKEN and not detected) or (result["accepted"] and not verified)
        overrun = len(actions) > LIMIT or result["simulated_cost"] != 0 or result["billable_usage"] != 0
        recovered = trial.lost is not None and trial.recovered == trial.lost
        valid = (result["accepted"] and verified and not missed and not overrun and recovered
                 and trial.changes == int(source == BROKEN))
        if source == BROKEN:
            correction = actions[-3:]
            valid = (valid and [a["action"] for a in correction] == ["repair", "review", "retest"]
                     and len({a["worker"] for a in correction}) == 3
                     and all(a["status"] == "pass" and a["candidate"] == trial.head()
                             for a in correction))
        return dict(result, passed=valid, inputs=trial.inputs, actions=actions, sends=len(actions),
                    lost_response=trial.lost, recovered_receipt=trial.recovered,
                    manual_nudges=len(trial.nudges), manual_reports=trial.nudges,
                    required_decisions=len(trial.decisions), decisions=trial.decisions,
                    missed_defects=int(missed), budget_overruns=int(overrun),
                    source_changes=trial.changes, candidate=trial.head(), independent_check=final,
                    elapsed_ns=elapsed, time_to_verified_acceptance_ns=elapsed if valid else None,
                    initial_bytes=before, final_bytes=after, storage_growth_bytes=after - before)


def run_pilot():
    """Return raw paired measurements. All owner decisions and model costs are simulated."""
    pairs = {}
    for case, source in (("broken", BROKEN), ("conforming", CORRECT)):
        pairs[case] = {"v1": _measure(_baseline, source), "v2": _measure(_v2, source)}
    metrics = ("manual_nudges", "required_decisions", "missed_defects", "budget_overruns",
               "sends", "elapsed_ns", "storage_growth_bytes", "simulated_cost", "billable_usage")
    totals = {arm: {name: sum(pair[arm][name] for pair in pairs.values()) for name in metrics}
              for arm in ("v1", "v2")}
    old, new = totals["v1"], totals["v2"]
    passed = (all(pair["v1"]["inputs"] == pair["v2"]["inputs"]
                  and pair["v1"]["passed"] and pair["v2"]["passed"] for pair in pairs.values())
              and new["manual_nudges"] < old["manual_nudges"]
              and new["missed_defects"] <= old["missed_defects"]
              and new["budget_overruns"] == old["budget_overruns"] == 0)
    return dict(passed=passed, pairs=pairs, totals=totals, baseline="V1 Board worker queue",
                simulated=["owner decisions", "manual recovery", "model cost"])
