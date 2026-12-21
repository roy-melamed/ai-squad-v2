"""Project-bound worker lifecycle and evidence delivery."""

from contextlib import contextmanager
from copy import deepcopy
import fcntl
from hashlib import sha256
import json
import math
import os

from .live_ledger import Ledger


_TERMINAL = ("pass", "fail", "refused")
_WORK = ("assess", "repair", "review", "test", "investigate")
_LOCAL = ("freeze", "input", "decision", "investigation", "policy-hold", "check-failure")
_ACTIONS = (*_WORK, "provision", "retire", "project", "stage", "publish", "attest")


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _key(*values):
    return sha256(_encode(values).encode()).hexdigest()


def _text(value):
    return type(value) is str and bool(value.strip()) and value == value.strip() and value.isprintable()


def _matches(value, expected):
    return isinstance(value, dict) and all(key in value and _encode(value[key]) == _encode(item)
                                           for key, item in expected.items())


def _covered_result(checks, job, receipt, *, final_fence=None):
    coverage = getattr(checks, "test_coverage", None)
    if coverage is None:
        valid = final_fence is None or final_fence()
        return (receipt["evidence"] if valid else None), []
    verified, missing = coverage(deepcopy(job), deepcopy(receipt), final_fence=final_fence)
    if missing or not verified:
        return None, missing
    return receipt["evidence"] + "/coverage/" + verified, []


def _gap(checks, source, result, missing):
    return dict(source=source["id"], pin=_key(source, result), missing=missing,
                observations=checks.test_coverage.fingerprint(source, result))


def _same_gap(checks, source, result, gap):
    covered, missing = _covered_result(checks, source, result)
    return (not covered and bool(missing) and result["status"] == "pass"
            and gap == _gap(checks, source, result, missing))


def _integer(value):
    return type(value) is int and value >= 0


class DeliveryLedger(Ledger):
    """Dedicated delivery journal. Provision its directory before enabling a writer."""

    def __init__(self, root, project, *, existing=False):
        super().__init__(root, project, existing=existing)

    @contextmanager
    def scan_lock(self):
        fd = os.open(str(self.path) + ".scan", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)


def _config(config, ledger):
    fields = ("project", "repository", "approval", "generation", "human", "coordinator")
    limits = ("max_repairs", "capacity", "next_check_seconds", "investigation_seconds")
    diagnostics = config.get("diagnostics", [])
    for field in ("review_supplements", "frozen_retests", "local_rework", "review_corrections", "review_setups"):
        pins = config.get(field, {})
        if (not isinstance(pins, dict) or any(
                not _text(key) or not isinstance(pin, str) or len(pin) != 64
                or not all(c in "0123456789abcdef" for c in pin) for key, pin in pins.items())):
            if field == "review_corrections":
                raise ValueError("invalid review correction pin")
            if field == "local_rework":
                raise ValueError("invalid local rework pin")
            raise ValueError("invalid review evidence pin" if field == "review_supplements"
                             else "invalid frozen retest pin")
    if (not all(_text(config.get(key)) for key in fields)
            or not all(_integer(config.get(key)) for key in limits)
            or type(config.get("repair_failed_checks", False)) is not bool
            or type(config.get("require_manifest", False)) is not bool
            or not isinstance(diagnostics, list) or not all(_text(key) for key in diagnostics)
            or len(set(diagnostics)) != len(diagnostics)
            or config["project"] != ledger.project):
        raise ValueError("invalid delivery project, authorization or limits")


def _snapshot(page, config):
    if not _matches(page, {**{key: config[key] for key in ("project", "repository")}, "complete": True}):
        raise ValueError("unverified tracker snapshot")
    if not _text(page.get("watermark")) or not isinstance(page.get("outcomes"), list):
        raise ValueError("incomplete tracker snapshot")
    outcomes = {}
    for item in page["outcomes"]:
        if (not isinstance(item, dict) or not all(_text(item.get(key)) for key in
                ("id", "revision", "criterion", "expected", "owner", "source"))
                or not all(type(item.get(key)) is bool for key in ("authorized", "held", "dependencies_ready"))
                or item["id"] in outcomes or not isinstance(item.get("replies"), list)
                or (item.get("projection") is not None and not isinstance(item["projection"], dict))):
            raise ValueError("invalid or duplicate outcome")
        question = item.get("question")
        if question is not None and (
            not isinstance(question, dict)
            or not all(_text(question.get(key)) for key in ("id", "recommendation", "tradeoff", "waiting"))
        ):
            raise ValueError("invalid question")
        outcomes[item["id"]] = item
    return outcomes


def _authorized(checks, config, page):
    approval = checks.authorize(deepcopy(config), deepcopy(page))
    return _matches(approval, {
        "verified": True, "writer": True,
        **{key: config[key] for key in ("project", "repository", "approval", "generation")},
    }) and _text(approval.get("evidence"))


def _binding(value, config, phase, excluded):
    return (
        _matches(value, {"project": config["project"], "repository": config["repository"], "verified": True})
        and all(_text(value.get(key)) for key in ("worker", "session", "lease", "principal"))
        and value["principal"] not in excluded and isinstance(value.get("capabilities"), list)
        and all(_text(action) for action in value["capabilities"]) and phase in value["capabilities"]
    )


def _terminal(receipt):
    return receipt is not None and receipt["status"] in _TERMINAL


def _guarded(job):
    packet = job["packet"]
    return ((job["action"] in ("investigate", "provision") and "gap" in packet)
            or (job["action"] in ("test", "provision") and "retest" in packet)
            or (job["action"] in ("repair", "provision") and "failed_check" in packet)
            or (job["action"] in ("review", "provision") and "review_supplement" in packet))


def _denied(job, receipt):
    return (_guarded(job)
            and _matches(receipt, {"status": "refused", "native_id": "local-denial/" + job["id"],
                                   "evidence": "supervisor/withheld-before-dispatch/" + job["id"]}))


def verified_rework(config, key, rows, closed_ack):
    """Exclude a pinned local attempt. No invented terminal or retirement receipt."""
    pin = config.get("local_rework", {}).get(key)
    recorded = {ref for j, _ in rows if j["action"] in ("provision", "repair")
                for ref in j["packet"].get("references", []) if ref.startswith("local-rework/")}
    if recorded and (not pin or recorded != {"local-rework/" + pin}):
        raise ValueError("local rework authority changed")
    if not pin:
        return None
    first = [(j, r) for j, r in rows if j["action"] == "repair" and j["packet"]["attempt"] == 1]
    if len(first) != 1:
        raise ValueError("no unique first repair")
    job, receipt = first[0]
    if (not job or not receipt or config["max_repairs"] not in (2, 3)
            or _key(job, receipt) != pin
            or any(j["action"] in ("publish", "stage", "attest", "review", "test")
                   and (j["revision"] == receipt.get("candidate")
                        or j["packet"].get("attempt") == 1
                        or j["packet"].get("repair", {}).get("id") == job["id"])
                   for j, _ in rows)):
        raise ValueError("unverified local rework")
    retirement = [r for j, r in rows if j["action"] == "retire"
                  and j["packet"]["work"] == job["id"]]
    if receipt["status"] == "pass" and len(retirement) == 1 and (retirement[0] or {}).get("status") == "pass":
        return job["id"]
    if (receipt["status"] == "received" and not retirement
            and any(j["action"] == "investigation" and j["packet"]["work"] == job["id"]
                    and j["packet"]["reason"] == "acknowledged worker stalled" for j, _ in rows)
            and closed_ack(job, receipt) is True):
        return job["id"]
    raise ValueError("local repair not closed")


class BeforeDispatchDenied(Exception):
    """The trusted supervisor denied a reservation before invoking any worker."""


class _Cycle:
    def __init__(self, config, ledger, tracker, worker, checks, now, report):
        self.config = config
        self.ledger = ledger
        self.tracker = tracker
        self.worker = worker
        self.checks = checks
        self.now = now
        self.report = report
        self.excluded_repairs = set()
        self.closed_setups = set()
        self.jobs = {job["id"]: (job, receipt) for job, receipt in ledger.rows()}
        foreign = [job for job, _ in self.jobs.values()
                   if job["action"] not in (*_ACTIONS, *_LOCAL)
                   or job["packet"].get("repository") != config["repository"]
                   or "generation" not in job["packet"]]
        if foreign:
            raise ValueError("ledger contains incompatible project operations")

    def _job(self, item, action, revision, worker, identity, **packet):
        config = self.config
        return {
            "id": _key(config["project"], config["repository"], config["generation"],
                       item["id"], item["criterion"], action, identity),
            "project": config["project"], "outcome": item["id"], "criterion": item["criterion"],
            "revision": revision, "worker": worker, "action": action,
            "packet": {
                "repository": config["repository"], "generation": config["generation"],
                "input_revision": item["revision"], "operation": action, **packet,
            },
        }

    def _records(self, item, action=None, current=True):
        return [
            (job, receipt) for job, receipt in self.jobs.values()
            if job["outcome"] == item["id"] and (action is None or job["action"] == action)
            and (not current or job["packet"]["generation"] == self.config["generation"])
        ]

    def _hold(self, item, reason):
        finding = f'{item["id"]}: {reason}'
        if finding not in self.report["held"]:
            self.report["held"].append(finding)

    def _record(self, job):
        existing = self.jobs.get(job["id"])
        if existing is not None:
            return existing[0] == job
        if not self.ledger.reserve(job):
            raise RuntimeError("delivery reservation conflict")
        self.jobs[job["id"]] = (job, None)
        return True

    def _observe(self, job, receipt, *, local=False):
        action, packet = job["action"], job["packet"]
        if not isinstance(receipt, dict) or (not local and _denied(job, receipt)):
            return False
        if receipt.get("status") == "pass":
            if action == "stage" and not _matches(receipt, {"verified": True, "protected": True,
                                                            "baseline": packet["input_revision"]}):
                return False
            if action == "provision":
                binding = receipt.get("binding")
                if (not _binding(binding, self.config, packet["phase"], packet["exclude"])
                        or not self._fresh(binding, job["id"])):
                    return False
            if action == "project" and not _matches(receipt, {"observed": packet["intent"]}):
                return False
            if action == "repair" and (
                not _text(receipt.get("candidate")) or receipt["candidate"] == job["revision"]
                or receipt["candidate"] in packet["exclude_revisions"]
            ):
                return False
        if action in (*_WORK, "retire") and not _matches(receipt, {
            key: packet["binding"][key] for key in ("session", "lease")
        }):
            return False
        if not self.ledger.observe(job, receipt):
            return False
        self.jobs[job["id"]] = (job, deepcopy(receipt))
        self.report["reconciled"].append(job["id"])
        return True

    def _effect(self, job, invoke, *, preflight=None):
        if job["id"] in self.jobs:
            return
        page = deepcopy(self.tracker.read())
        current = _snapshot(page, self.config).get(job["outcome"])
        if current != self.current_item or not _authorized(self.checks, self.config, page):
            self._hold({"id": job["outcome"]}, "current observation or authorization changed")
            return
        if preflight is not None and not preflight():
            self._hold({"id": job["outcome"]}, "candidate evidence changed before delivery")
            return
        if not self._record(job):
            return
        try:
            if _guarded(job):
                if not preflight or not preflight():
                    raise BeforeDispatchDenied()
            receipt = invoke(deepcopy(job))
        except BeforeDispatchDenied:
            if not _guarded(job):
                raise
            # Record the supervisor's own refusal. No worker acknowledgment
            # or external result is asserted and the reservation cannot replay.
            receipt = dict(job, status="refused", native_id="local-denial/" + job["id"],
                           evidence="supervisor/withheld-before-dispatch/" + job["id"])
            if job["action"] in _WORK:
                binding = job["packet"]["binding"]
                receipt.update(session=binding["session"], lease=binding["lease"])
            if not self._observe(job, receipt, local=True):
                raise RuntimeError("unrecorded supervisor refusal")
            self._hold({"id": job["outcome"]}, "check changed after reservation")
            return
        except Exception:
            self.report["sent"].append(job["id"])
            self.report["errors"].append(job["id"] + ": uncertain " + job["action"])
            self._hold({"id": job["outcome"]}, job["action"] + " receipt unresolved")
            return
        self.report["sent"].append(job["id"])
        try:
            if not self._observe(job, receipt):
                self._hold({"id": job["outcome"]}, job["action"] + " receipt unresolved")
        except Exception:
            self.report["errors"].append(job["id"] + ": uncertain " + job["action"])
            self._hold({"id": job["outcome"]}, job["action"] + " receipt unresolved")

    def _rework(self, key):
        return verified_rework(self.config, key, self._records({"id": key}),
                               getattr(self.worker, "closed_ack", lambda *_: False))

    def _closed_review(self, job, receipt):
        packet = job["packet"]
        pin = self.config.get("review_setups", {}).get(job["outcome"])
        if not (pin and receipt is None and job["action"] == "provision"
                and packet.get("phase") == "review" and not _guarded(job)
                and packet["generation"] == self.config["generation"] and pin == _key(job)):
            return False
        # Only the original setup can be superseded. A second setup failure
        # or a partial assignment must stay pending, even after a restart.
        identity = [packet["input_revision"], "review", packet["attempt"]]
        retired = []
        for prior, result in self._records({"id": job["outcome"]}):
            if prior["id"] == job["id"]:
                break
            if prior["action"] == "retire" and result and result["status"] == "pass":
                retired.append(prior["packet"]["work"])
            if (prior["action"] in ("provision", "review")
                    and all(prior["packet"][k] == packet[k] for k in ("input_revision", "phase", "attempt"))):
                return False
        if retired:
            identity.append(sorted(set(retired)))
        expected = _key(self.config["project"], self.config["repository"], packet["generation"],
                        job["outcome"], job["criterion"], "provision", identity)
        return (job["id"] == expected and self.worker.closed_setup(deepcopy(job)) is True)

    def recover(self):
        for job, receipt in list(self.jobs.values()):
            if job["action"] in _LOCAL or _terminal(receipt):
                continue
            if job["action"] == "repair" and job["packet"]["attempt"] == 1:
                try:
                    if self._rework(job["outcome"]) == job["id"]:
                        continue
                except ValueError:
                    pass  # A new terminal result must still be read back.
            adapter = self.tracker if job["action"] == "project" else self.worker
            if job["action"] in ("stage", "publish", "attest"):
                adapter = getattr(self.checks, job["action"], None)
            try:
                if self._closed_review(job, receipt):
                    self.closed_setups.add(job["id"])
                    continue
                if self._observe(job, adapter.readback(deepcopy(job))):
                    continue
            except Exception:
                self.report["errors"].append(job["id"] + ": readback unavailable")
            self._hold({"id": job["outcome"]}, job["action"] + " receipt unresolved")

    def _fresh(self, binding, own=None):
        for job, receipt in self.jobs.values():
            if job["id"] == own:
                continue
            prior = job["packet"].get("binding") or (receipt or {}).get("binding")
            if prior and (prior["session"] == binding["session"] or prior["lease"] == binding["lease"]):
                return False
        return True

    def _active_leases(self):
        leases = set()
        retired = set()
        unresolved = 0
        for job, receipt in self.jobs.values():
            action = job["action"]
            if action == "provision" and not _terminal(receipt) and job["id"] not in self.closed_setups:
                unresolved += 1
            binding = job["packet"].get("binding") or (receipt or {}).get("binding")
            if binding and not _denied(job, receipt):
                leases.add(binding["lease"])
                if job["id"] in self.excluded_repairs:
                    retired.add(binding["lease"])
                if action == "retire" and receipt and receipt["status"] == "pass":
                    retired.add(binding["lease"])
        return unresolved + len(leases - retired)

    def _freeze(self, item):
        freeze = self._job(item, "freeze", self.config["approval"], "local", "criteria",
                           expected=item["expected"], approval=self.config["approval"])
        # The first input revision is provenance, while subsequent inputs may change.
        frozen = self._records(item, "freeze")
        if frozen:
            previous = frozen[0][0]
            if (previous["criterion"] != item["criterion"]
                    or previous["packet"]["expected"] != item["expected"]
                    or previous["packet"]["approval"] != self.config["approval"]):
                return False
        elif not self._record(freeze):
            return False
        inputs = self._records(item, "input")
        if inputs and inputs[-1][0]["revision"] == item["revision"]:
            return True
        if any(job["revision"] == item["revision"] for job, _ in inputs):
            return False
        return self._record(self._job(item, "input", item["revision"], "local", item["revision"]))

    def _matching_replies(self, item, question_id, revision, allowed):
        return [
            reply for reply in item["replies"]
            if _matches(reply, {"verified": True, "author": self.config["human"],
                                "revision": revision, "question": question_id})
            and reply.get("edited", False) is False and _text(reply.get("id"))
            and reply.get("decision") in allowed
        ]

    def _decisions_current(self, item):
        for job, _ in self._records(item, "decision"):
            packet = job["packet"]
            if packet["input_revision"] != item["revision"]:
                continue
            original = packet["reply"]
            allowed = ("proceed",) if original["decision"] == "proceed" else ("accept", "reject")
            matching = self._matching_replies(item, original["question"], original["revision"], allowed)
            by_id = [reply for reply in item["replies"] if isinstance(reply, dict)
                     and reply.get("id") == original["id"]]
            if (not matching or any(reply != original for reply in matching)
                    or not by_id or any(reply != original for reply in by_id)):
                return False
            if original["decision"] == "proceed" and (
                not item.get("question") or item["question"]["id"] != original["question"]
                or packet.get("question", item["question"]) != item["question"]
            ):
                return False
        return True

    def _decision(self, item, question, revision, allowed):
        candidates = {}
        for reply in self._matching_replies(item, question["id"], revision, allowed):
            if reply["id"] in candidates and candidates[reply["id"]] != reply:
                return "conflict"
            if any(isinstance(other, dict) and other.get("id") == reply["id"] and other != reply
                   for other in item["replies"]):
                return "conflict"
            candidates[reply["id"]] = reply
        if not candidates:
            return None
        if len(candidates) != 1:
            return "conflict"
        reply = next(iter(candidates.values()))
        job = self._job(item, "decision", revision, self.config["human"],
                        [question["id"], revision], reply=reply, question=question)
        stored = self.jobs.get(job["id"])
        if stored and stored[0]["packet"].get("question", question) == question:
            return reply["decision"] if stored[0]["packet"]["reply"] == reply else "conflict"
        if not self._record(job):
            return "conflict"
        return reply["decision"]

    def _policy_held(self, item):
        history = self._records(item, "policy-hold", current=False)
        previous = history[-1][0] if history else None
        if previous and previous["packet"]["held"] and previous["revision"] != item["revision"]:
            return True
        if item["held"] or previous:
            if previous is None or previous["packet"]["held"] != item["held"]:
                self._record(self._job(item, "policy-hold", item["revision"], "local",
                                       len(history), held=item["held"]))
        return item["held"]

    def _investigation(self, item, job, reason):
        record = self._job(item, "investigation", job["revision"], "local", job["id"],
                           work=job["id"], reason=reason, owner=self.config["coordinator"],
                           deadline=self.now + self.config["investigation_seconds"],
                           next_check=self.now + self.config["next_check_seconds"])
        if record["id"] not in self.jobs:
            self._record(record)
        packet = self.jobs[record["id"]][0]["packet"]
        return {key: packet[key] for key in ("owner", "deadline", "next_check")}

    def _review_conflict(self, item, rejected, published, receipt, attempt, pin):
        # A reservation commits us to one kind of follow-up, even if its
        # acknowledgement was lost or its configuration was later removed.
        marker = "review-correction/" + _key(published, rejected, receipt)
        for job, _ in self._records(item):
            packet = job["packet"]
            if packet.get("input_revision") != item["revision"]:
                continue
            if (job["action"] in ("provision", "repair") and packet.get("phase") == "repair"
                    and packet.get("attempt") == attempt + 1):
                recorded = marker in packet.get("references", [])
                if recorded != bool(pin) or (recorded and marker != "review-correction/" + pin):
                    return True
            if pin and ((packet.get("review_supplement") or {}).get("rejection") == rejected["id"]
                        or (job["action"] in ("attest", "stage", "test", "provision")
                            and (job["revision"] == rejected["revision"]
                                 or (packet.get("integration") or {}).get("revision") == rejected["revision"])
                            and (job["action"] != "provision" or packet["phase"] == "test"))):
                return True
        return False

    def _cancelled(self, item):
        # Only a successful retirement naming the provision itself is cancellation.
        return {j["packet"]["work"] for j, r in self._records(item, "retire")
                if r and r["status"] == "pass"}

    def _phase_record(self, item, action, phase, attempt):
        cancelled = self._cancelled(item) if action == "provision" else set()
        for job, receipt in self._records(item, action):
            packet = job["packet"]
            # A cancelled correction consumes its provision opportunity.
            # Oscillating check evidence must never mint a new reservation.
            if job["id"] in self.closed_setups or (job["id"] in cancelled and not _guarded(job)):
                continue
            if (packet["input_revision"], packet["phase"], packet["attempt"]) == (
                item["revision"], phase, attempt,
            ):
                return job, receipt
        return None, None

    def _start_work(self, item, phase, attempt, candidate, excluded, references, integration, revisions, review,
                    failed=None, supplement=None, retest=None, gap=None):
        provision, found = self._phase_record(item, "provision", phase, attempt)
        if provision:
            if not _terminal(found):
                return "provision receipt unresolved"
            if found["status"] != "pass":
                return "provision " + found["status"]
            binding = found["binding"]
        elif self._active_leases() >= self.config["capacity"]:
            return "worker capacity unavailable"
        else:
            binding = None

        available = self.worker.discover(self.config["project"], self.config["repository"])
        if not isinstance(available, list) or any(not isinstance(row, dict) for row in available):
            return "invalid discovery"
        sessions = [row.get("session") for row in available]
        leases = [row.get("lease") for row in available]
        eligible = [
            row for row in available
            if _binding(row, self.config, phase, excluded)
            and sessions.count(row["session"]) == 1 and leases.count(row["lease"]) == 1
        ]
        if binding is not None:
            if binding not in eligible or not self._fresh(binding, provision["id"]):
                return "provisioned binding missing, stale or reused"
        else:
            binding = next((row for row in sorted(eligible, key=lambda row: (
                row["principal"], row["worker"], row["session"],
            )) if self._fresh(row)), None)
        identity = [item["revision"], phase, attempt]
        packet = {
            "phase": phase, "attempt": attempt, "exclude": sorted(excluded),
            "expected": item["expected"], "references": references,
            "exclude_revisions": revisions, "integration": integration,
        }
        if phase == "investigate":
            packet["gap"] = gap
            source, result = self.jobs[gap["source"]]
            packet["coverage_scope"] = self.checks.test_coverage.scope(source, result)
        if phase == "test" and retest:
            packet["retest"] = retest
        if phase == "review" and supplement:
            packet["review_supplement"] = supplement
        if phase == "repair" and failed:
            packet["failed_check"] = failed[2]
        if phase == "test":
            prior = [j for j, _ in self._records(item, "provision")
                     if j["packet"]["phase"] == phase and j["packet"]["attempt"] == attempt
                     and j["packet"]["input_revision"] == item["revision"]]
            if any(j["revision"] != candidate or not _matches(j["packet"], packet) for j in prior):
                self._cancel_unused_test(item, attempt)
                return "provisioned scope or evidence changed"
        elif provision is not None and (
            provision["revision"] != candidate or not _matches(provision["packet"], packet)
        ):
            return "provisioned scope or evidence changed"
        preflight = None
        source = getattr(self.checks, "existing", None)
        existing = source.candidate(item["id"]) if source is not None else None
        changed = False
        if existing is not None and phase in ("review", "repair"):
            def preflight():
                nonlocal changed
                changed = not source.current(item["id"], existing)
                return not changed
        if phase == "review" and supplement:
            previous = preflight

            def preflight():
                nonlocal changed
                try:
                    changed = ((previous is not None and not previous())
                               or not self.checks.stage.supplement_current(supplement))
                except Exception:
                    changed = True
                return not changed
        if phase == "repair" and failed:
            previous = preflight

            def preflight():
                nonlocal changed
                try:
                    changed = ((previous is not None and not previous())
                               or self.checks.stage.failed_checks(failed[0]) != failed[1])
                except Exception:
                    # No verified input. Retire an unused lease as for a stale result.
                    changed = True
                return not changed
        if phase == "test":
            def preflight():
                nonlocal changed
                proof = self._proof(item, review["revision"], review)
                changed = _encode(proof) != _encode(integration)
                return not changed

        if phase == "investigate":
            def preflight():
                nonlocal changed
                source, result = self.jobs[gap["source"]]
                proof = self._proof(item, review["revision"], review) if review else None
                changed = (_encode(proof) != _encode(integration)
                           or not _same_gap(self.checks, source, result, gap))
                return not changed

        if binding is None:
            available = getattr(self.worker, "available", None)
            if available is not None and available(
                self.config["project"], self.config["repository"], phase, sorted(excluded),
            ) is not True:
                return "worker capacity or capability unavailable"
            cancelled = self._cancelled(item)
            if cancelled:
                identity.append(sorted(cancelled))
            job = self._job(item, "provision", candidate, "provisioner", identity, **packet)
            if job["id"] in self.closed_setups:
                if self.jobs[job["id"]] != (job, None) or not self._closed_review(job, None):
                    return "review setup changed"
                job = self._job(item, "provision", candidate, "provisioner",
                                [*identity, "replace", _key(job)], **packet)
            self._effect(job, self.worker.provision, preflight=preflight)
        else:
            job = self._job(item, phase, candidate, binding["worker"], identity, **packet,
                            binding=binding)
            self._effect(job, lambda reserved: self.worker.send(reserved, reserved["packet"]),
                         preflight=preflight)
        observed = self.jobs.get(job["id"], (None, None))[1] or {}
        if changed or _denied(job, observed):
            # A provisioned worker whose input changed has no work receipt.
            # Retire that exact unused lease without dispatching a replacement.
            if provision is not None:
                unused = dict(provision, worker=binding["worker"],
                              packet=dict(provision["packet"], binding=binding))
                self._retirement(item, unused, True)
            if phase == "review" and supplement:
                return "review checks changed"
            if phase == "repair" and failed:
                return "failed check requires reconciliation"
            if phase == "test":
                return "current CI and protected integration"
            if phase == "investigate":
                return "coverage changed before investigation"
            return "existing change requires reconciliation"
        return None

    def _retirement(self, item, job, run):
        packet = job["packet"]
        action = self._job(item, "retire", job["revision"], job["worker"], job["id"],
                           phase=packet["phase"], attempt=packet["attempt"],
                           binding=packet["binding"], work=job["id"])
        previous = self.jobs.get(action["id"])
        if previous and previous[1] and previous[1]["status"] == "pass":
            return None
        if run and previous is None:
            self._effect(action, self.worker.retire)
        return "retire" if previous is None or not _terminal(previous[1]) else "held"

    def _external(self, item, action, run):
        """One reservation per effect. A lost result only permits readback."""
        prior = self.jobs.get(action["id"])
        if prior:
            if prior[0] == action and prior[1] and prior[1]["status"] == "pass":
                return prior[1]
            return None
        adapter = getattr(self.checks, action["action"])
        if run and adapter.ready(action):
            source = getattr(self.checks, "existing", None)
            existing = source.candidate(item["id"]) if source is not None else None

            review_packet = action["packet"].get("review", {}).get("packet", {})
            supplement = review_packet.get("review_supplement")

            def candidate_current():
                return ((existing is None or source.current(item["id"], existing))
                        and (not supplement or self.checks.stage.supplement_current(supplement)))

            def current():
                page = deepcopy(self.tracker.read())
                return (_snapshot(page, self.config).get(item["id"]) == item
                        and _authorized(self.checks, self.config, page) and candidate_current())

            self._effect(action, lambda reserved: adapter.submit(reserved, current),
                         preflight=candidate_current if existing is not None or supplement else None)
        return None

    def _proof(self, item, candidate, review):
        try:
            proof = self.checks.integration(
                deepcopy(self.config), deepcopy(item), candidate, deepcopy(review),
            )
        except Exception:
            return None
        if (not _matches(proof, {
            "verified": True, "project": self.config["project"], "repository": self.config["repository"],
            "outcome": item["id"], "revision": candidate, "review": review["native_id"],
            "baseline": item["revision"],
            "checks": "pass", "protected": True,
        }) or not all(_text(proof.get(key)) for key in ("baseline", "frozen", "evidence"))):
            return None
        if self.config.get("require_manifest", False) or "manifest" in proof or "digest" in proof:
            manifest = proof.get("manifest")
            if (not _matches(manifest, {"head": candidate, "baseline": proof["baseline"],
                                        "frozen": proof["frozen"]})
                    or proof.get("digest") != sha256(_encode(manifest).encode()).hexdigest()):
                return None
        if getattr(self.checks, "stage", None) is not None:
            prior = [(job, receipt) for job, receipt in self._records(item, "stage")
                     if job["packet"]["review"] == review]
            if len(prior) != 1 or not _matches(prior[0][1], {"status": "pass",
                                                             "native_id": proof["frozen"],
                                                             "digest": proof.get("digest")}):
                return None
        return proof

    def _cancel_unused_test(self, item, attempt, phase="test"):
        job, receipt = self._phase_record(item, "provision", phase, attempt)
        if not receipt or receipt["status"] != "pass":
            return
        binding = receipt["binding"]
        if any(j["packet"].get("binding") == binding for j, _ in self._records(item)):
            # Never cancel in-flight, uncertain or previously retired work.
            return
        unused = dict(job, worker=binding["worker"], packet=dict(job["packet"], binding=binding))
        self._retirement(item, unused, True)

    def _retire_stale(self, item, records, run):
        for job, receipt in records:
            action, packet = job["action"], job["packet"]
            stale = (packet["input_revision"] != item["revision"]
                     or packet["generation"] != self.config["generation"])
            if not _terminal(receipt):
                continue
            # Recover a completed retest lease even when a later change to
            # integration evidence prevents replaying its decision path.
            if action in _WORK and (stale or receipt["status"] == "refused" or "retest" in packet or "gap" in packet):
                if packet["generation"] != self.config["generation"]:
                    # The original grant owns its cleanup authority.
                    continue
                original = {**item, "revision": packet["input_revision"], "criterion": job["criterion"]}
                if _denied(job, receipt):
                    # A discovered worker never received work and owns no
                    # provision here. Only release a lease we actually acquired.
                    binding = packet["binding"]
                    provisions = [prior for prior, result in records
                                  if prior["action"] == "provision" and result
                                  and result.get("binding") == binding]
                    if not provisions:
                        continue
                    provision, = provisions
                    job = dict(provision, worker=binding["worker"],
                               packet=dict(provision["packet"], binding=binding))
                if self._retirement(original, job, run):
                    return True
            if action == "provision" and stale and receipt["status"] == "pass":
                binding = receipt["binding"]
                if any(other["action"] in _WORK and other["packet"]["binding"] == binding
                       for other, _ in records):
                    continue
                if packet["generation"] != self.config["generation"]:
                    continue
                original = {**item, "revision": packet["input_revision"], "criterion": job["criterion"]}
                provisioned = {**job, "worker": binding["worker"], "packet": {**packet, "binding": binding}}
                if self._retirement(original, provisioned, run):
                    return True
        return False

    def _view(self, item, state, next_action, candidate=None, last=None, question=None, owner=None):
        if last is None:
            results = [
                receipt["evidence"] for job, receipt in self._records(item)
                if job["action"] in _WORK and job["packet"]["input_revision"] == item["revision"]
                and _terminal(receipt)
            ]
            last = results[-1] if results else None
        return {
            "state": state, "owner": owner or self.config["coordinator"],
            "candidate": candidate or item["revision"], "last_result": last,
            "next_action": next_action, "question": question,
        }

    def _stalled_view(self, item, records):
        stalled = getattr(self.worker, "stalled", None)
        for job, receipt in records:
            if (job["action"] not in _WORK or not receipt or receipt["status"] != "received"
                    or job["packet"]["generation"] != self.config["generation"]):
                continue
            watched = any(prior["action"] == "investigation" and prior["packet"]["work"] == job["id"]
                          for prior, _ in records)
            if watched or (callable(stalled) and stalled(deepcopy(job)) is True):
                reason = "acknowledged worker stalled"
                original = {**item, "revision": job["packet"]["input_revision"], "criterion": job["criterion"]}
                view = self._view(item, "investigation", reason, candidate=job["revision"])
                return {**view, **self._investigation(original, job, reason)}
        return None

    def _failed_check(self, item, action, published):
        ident = action["id"]
        marker = self._job(item, "check-failure", action["revision"], "local", ident, stage_job=action)
        previous = self.jobs.get(marker["id"])
        if previous:
            marker["packet"]["proof"] = previous[0]["packet"]["proof"]
            if previous != (marker, None):
                raise ValueError("inconsistent failure record")
            return marker
        proof = self.checks.stage.failed_checks(action)
        if not proof:
            return None
        if (proof["head"] != action["revision"] or proof["base"] != item["revision"]
                or proof["url"] != published["evidence"] or self.checks.stage.failed_checks(action) != proof):
            raise ValueError("changed required check failure")
        marker["packet"]["proof"] = proof
        if not self._record(marker):
            raise ValueError("unconfirmed CI failure record")
        return marker

    def _gap_view(self, item, source, result, missing, excluded, revisions, review, run):
        """One independent diagnostic per original passing receipt. Never replay the test."""
        key, revision = source["id"], source["revision"]
        gap = _gap(self.checks, source, result, missing)
        phase = "investigate"
        job, receipt = self._phase_record(item, phase, phase, key)
        provision, ready = self._phase_record(item, "provision", phase, key)
        last = result["evidence"]

        def view(state, action, owner=None):
            return self._view(item, state, action, candidate=revision, last=last, owner=owner)

        if job:
            if not _terminal(receipt):
                if receipt and receipt["status"] == "received":
                    return view("active", phase, self.config["coordinator"])
                return view("held", "investigation readback")
            if (job["revision"] != revision or job["packet"]["gap"] != gap
                    or job["packet"]["binding"]["principal"] in excluded):
                return view("held", "reconcile changed investigation evidence")
            # A diagnostic can identify a prerequisite. Only the independent
            # coverage reader can turn its source into a verified result.
            last = receipt["evidence"]
            finding = last.partition("/")[0]
            reason = {"simulation-only": "Test adapter uses simulation. Connect a live verifier for ",
                      "missing-record": "Restore the signed observation record for ",
                      "access-required": "Enable an authorized verifier for ",
                      "environment-missing": "Restore the test environment for ",
                      "invalid-proof": "Reconcile invalid proof for "}.get(
                          finding, "Reconcile missing evidence for ")
            return view("held", reason + ", ".join(missing))
        if provision:
            if provision["id"] in self._cancelled(item):
                return view("held", "coverage investigation cancelled")
            if not ready or ready["status"] != "pass":
                return view("held", "investigation provision readback")
            if provision["packet"]["gap"] != gap or provision["revision"] != revision:
                if run:
                    self._cancel_unused_test(item, key, phase)
                return view("held", "reconcile changed investigation scope")
        if run:
            reason = self._start_work(item, phase, key, revision, excluded, [last],
                                      source["packet"]["integration"], revisions, review, gap=gap)
            if reason:
                return view("held", reason)
        return view("open", phase, item["owner"])

    def _evaluation(self, item, run):
        view = lambda state, action, **fields: self._view(item, state, action, **fields)
        policy_held = self._policy_held(item)
        if not item["authorized"] or policy_held or not item["dependencies_ready"]:
            return view("held", "policy or dependency hold")
        if not self._freeze(item):
            return view("held", "changed approval, criterion or stale input")

        records = self._records(item, current=False)
        if item["id"] in getattr(self.checks, "epic_children", {}) and any(
                reply.get("decision") in ("accept", "reject") for reply in item["replies"]):
            return view("held", "earlier ticket decision requires reconciliation")
        if not self._decisions_current(item):
            return view("held", "consumed reply missing, changed or conflicting", owner=self.config["human"])
        if item.get("technical_complete") and run:
            # Reconstruct proof without permitting new delivery on closed children.
            result = self._evaluation(item, run=False)
            if result["state"] != "verified":
                return view("held", "reconcile changed proof on completed ticket")
            return result
        try:
            excluded = self._rework(item["id"])
        except ValueError:
            return view("held", "reconcile local rework")
        if excluded:
            prior = self.jobs[excluded][0]
            if (prior["revision"] != item["revision"] or prior["criterion"] != item["criterion"]
                    or prior["packet"]["input_revision"] != item["revision"]):
                return view("held", "changed local rework input")
            self.excluded_repairs.add(excluded)
        stalled_view = self._stalled_view(item, [(j, r) for j, r in records if j["id"] != excluded])
        if stalled_view is not None:
            return stalled_view
        if any(job["action"] == "investigation" and job["packet"]["reason"] == "bounded correction exhausted"
               and job["packet"]["generation"] == self.config["generation"]
               and job["packet"]["input_revision"] != item["revision"] for job, _ in records):
            return view("held", "prior bounded correction exhausted")
        if any(job["action"] in _ACTIONS and not _terminal(receipt)
               and (job["packet"]["input_revision"] != item["revision"]
                    or job["packet"]["generation"] != self.config["generation"])
               for job, receipt in records):
            return view("held", "prior operation requires readback")
        if any(job["action"] == "project" and (not _terminal(receipt) or receipt["status"] != "pass")
               for job, receipt in records):
            return view("held", "tracker mutation requires reconciliation")
        if self._retire_stale(item, records, run):
            return view("held", "prior worker retirement")
        if any(receipt and receipt["status"] == "refused" and job["action"] in _ACTIONS
               for job, receipt in records):
            return view("held", "durable refusal")

        question = item.get("question")
        if question:
            decision = self._decision(item, question, item["revision"], ("proceed",))
            if decision != "proceed":
                return view("held" if decision == "conflict" else "decision", "human reply",
                            question=question, owner=self.config["human"])

        candidate = item["revision"]
        revisions = [candidate]
        references = []
        authors = set()
        producers = set()
        verifiers = set()
        phase, attempt, last, review = "assess", 0, None, None
        published = failed = supplement = retest = original_proof = None
        source = getattr(self.checks, "existing", None)
        existing = source.candidate(item["id"]) if source is not None else None
        if existing is not None:
            if (existing["base"], existing["criterion"]) != (candidate, item["criterion"]):
                return view("held", "existing change requires reconciliation")
            candidate = existing["revision"]
            revisions.append(candidate)
            authors.add(existing["author"])
            producers.update(authors)
            references.append(existing["reference"])
            phase = "review"
        while True:
            integration = None
            if phase == "test":
                if getattr(self.checks, "stage", None) is not None:
                    action = self._job(item, "stage", candidate, "integration", review["id"], review=review)
                    # A reserved merge, including a lost response, can only be reconciled.
                    if (published and action["id"] not in self.jobs
                            and self.config.get("repair_failed_checks", False)):
                        record = self._failed_check(item, action, published)
                        if record:
                            if attempt >= self.config["max_repairs"]:
                                reason = "bounded correction exhausted"
                                return {**view("investigation", reason, candidate=candidate, last=last),
                                        **self._investigation(item, record, reason)}
                            proof = record["packet"]["proof"]
                            failed = action, proof, record["id"]
                            last = "check-failure/" + record["id"] + "/" + _key(proof)
                            references.append(last)
                            phase, attempt = "repair", attempt + 1
                            candidate, published = item["revision"], None
                            continue
                    if not self._external(item, action, run):
                        waiting = ("protected stage readback" if action["id"] in self.jobs else
                                   "await independent approval and current protected checks")
                        return view("held", waiting, candidate=candidate, last=last)
                integration = self._proof(item, candidate, review)
                if integration is None or (retest and _encode(integration) != original_proof):
                    if run:
                        self._cancel_unused_test(item, attempt)
                        if not retest:
                            self._cancel_unused_test(item, attempt + 1)
                        for prior, _ in self._records(item, "test"):
                            self._cancel_unused_test(item, prior["id"], "investigate")
                    return view("held", "current CI and protected integration", candidate=candidate, last=last)
                candidate = integration["frozen"]
                if candidate not in revisions:
                    revisions.append(candidate)
            job, receipt = self._phase_record(item, phase, phase, attempt)
            if job is None:
                provision, proof = self._phase_record(item, "provision", phase, attempt)
                if retest and provision and provision["id"] in self._cancelled(item):
                    return view("held", "frozen retest cancelled", candidate=candidate, last=last)
                if supplement and phase == "review" and provision and provision["id"] in self._cancelled(item):
                    return view("held", "review checks changed", candidate=candidate, last=last)
                if failed and provision and provision["id"] in self._cancelled(item):
                    return view("held", "failed check requires reconciliation", candidate=candidate, last=last)
                if provision and (not _terminal(proof) or proof["status"] != "pass"):
                    return view("held", "provision readback", candidate=candidate, last=last)
                if run:
                    reason = self._start_work(
                        item, phase, attempt, candidate,
                        verifiers if phase == "repair" else authors if phase == "review" else producers,
                        references, integration, revisions, review, failed, supplement, retest,
                    )
                    if reason:
                        self._hold(item, reason)
                        return view("held", reason, candidate=candidate, last=last)
                return view("open", phase, candidate=candidate, last=last, owner=item["owner"])
            if phase == "test" and job["packet"].get("retest") != retest:
                return view("held", "retest context changed", candidate=candidate, last=last)
            if phase == "review" and job["packet"].get("review_supplement") != supplement:
                return view("held", "review context changed", candidate=candidate, last=last)
            if job["revision"] != candidate:
                if run:
                    self._cancel_unused_test(item, job["id"], "investigate")
                return view("held", "candidate mismatch", candidate=candidate, last=last)
            if job["id"] == excluded:
                # Start from the unchanged base with a new identity and references.
                principal = job["packet"]["binding"]["principal"]
                authors.add(principal)
                producers.add(principal)
                references.append("local-rework/" + _key(job, receipt))
                if receipt.get("candidate"):
                    revisions.append(receipt["candidate"])
                attempt += 1
                continue
            if not _terminal(receipt):
                acknowledged = receipt is not None and receipt["status"] == "received"
                return view("active" if acknowledged else "held", phase if acknowledged else "worker readback",
                            candidate=candidate, last=last, owner=job["worker"] if acknowledged else None)

            last = receipt["evidence"]
            retire = self._retirement(item, job, run)
            if retire:
                return view("held" if retire == "held" else "open", retire, candidate=candidate, last=last)
            if receipt["status"] == "refused":
                return view("held", "worker refusal", candidate=candidate, last=last)
            if phase == "assess" and item["id"] in self.config.get("diagnostics", []):
                reason = f'diagnostic {receipt["status"]}: technical follow-up'
                return {**view("investigation", reason, candidate=candidate, last=last),
                        **self._investigation(item, job, reason)}
            references = [*references, last]
            principal = job["packet"]["binding"]["principal"]
            if phase == "repair":
                authors.add(principal)
            if phase != "assess":
                producers.add(principal)
            if phase in ("review", "test"):
                verifiers.add(principal)
            if receipt["status"] == "fail":
                if phase == "test" and getattr(self.checks, "stage", None) is not None:
                    # Only the first failure can be selected. Replay the same
                    # protected integration from the reviewed head on each scan.
                    pin = self.config.get("frozen_retests", {}).get(item["id"])
                    if (pin and retest is None and review is not None
                            and _encode(job["packet"]["integration"]) == _encode(integration)
                            and pin == _key(job, receipt)
                            and any(j["packet"]["work"] == job["id"]
                                    and j["packet"]["reason"] in (
                                        "bounded correction exhausted",
                                        "frozen retest failed, reconcile new protected baseline")
                                    for j, _ in self._records(item, "investigation"))):
                        # An independent tester can use a fresh lease for this
                        # same build only. All other producer exclusions stand.
                        producers.remove(principal)
                        original_proof = _encode(integration)
                        retest = pin
                        attempt += 1
                        candidate = review["revision"]
                        continue
                    if run and not retest:
                        self._cancel_unused_test(item, attempt + 1)
                # A newly authorized correction after exhaustion is bound to
                # the exact published revision and failed independent review.
                # Do not increase the normal limit or reuse a review session.
                pin = self.config.get("review_corrections", {}).get(item["id"])
                if attempt != self.config["max_repairs"]:
                    pin = None
                if (phase == "review" and published and supplement is None
                        and self._review_conflict(item, job, published, receipt, attempt, pin)):
                    return view("held", "conflicting review history", candidate=candidate, last=last)
                if (pin and phase == "review" and published and supplement is None
                        and attempt == self.config["max_repairs"]
                        and published["revision"] == job["revision"]
                        and pin == _key(published, job, receipt)
                        and any(j["packet"]["work"] == job["id"]
                                and j["packet"]["reason"] == "bounded correction exhausted"
                                for j, _ in self._records(item, "investigation"))):
                    references.append("review-correction/" + pin)
                    candidate, published = item["revision"], None
                    phase, attempt = "repair", attempt + 1
                    continue
                # An explicit investigation can authorize one more independent
                # review with previously missing CI evidence, never more edits.
                if (phase == "review" and published and attempt == self.config["max_repairs"]
                        and self.config.get("review_supplements", {}).get(item["id"])):
                    # Direct discovery skips provisioning. Recover either
                    # reservation even after the PR is no longer open.
                    prior, _ = self._phase_record(item, "review", "review", attempt + 1)
                    if not prior:
                        prior, _ = self._phase_record(item, "provision", "review", attempt + 1)
                    plan = (prior["packet"].get("review_supplement") if prior
                            else self.checks.stage.supplement(published, receipt))
                    if (not plan or _key(plan) != self.config["review_supplements"][item["id"]]
                            or plan["rejection"] != receipt["id"] or plan["prior"] != _key(receipt)
                            or plan["publication"] != published["id"] or plan["head"] != candidate
                            or plan["base"] != item["revision"] or not plan["checks"]):
                        return view("held", "unverified review evidence", candidate=candidate, last=last)
                    supplement = plan
                    attempt += 1
                    continue
                if attempt >= self.config["max_repairs"]:
                    reason = "bounded correction exhausted"
                    return {**view("investigation", reason, candidate=candidate, last=last),
                            **self._investigation(item, job, reason)}
                if phase == "test" and getattr(self.checks, "stage", None) is not None:
                    reason = "frozen retest failed, reconcile new protected baseline"
                    return {**view("investigation", reason, candidate=candidate, last=last),
                            **self._investigation(item, job, reason)}
                if phase == "review" and getattr(self.checks, "publish", None) is not None:
                    # Never build on a rejected tree. Retain its verdict and PR as
                    # references, and exclude previously packaged revisions.
                    candidate, published = item["revision"], None
                attempt += 1
                phase = "repair"
                # A fresh session may re-review a corrected head. Authors never
                # review, reviewers never repair and neither may independently test.
                continue
            if phase == "repair":
                failed = None
                candidate = receipt["candidate"]
                revisions.append(candidate)
                if getattr(self.checks, "publish", None) is not None:
                    action = self._job(item, "publish", candidate, "publication", job["id"], repair=receipt)
                    published = self._external(item, action, run)
                    if not published:
                        return view("held", "verify publication of repair", candidate=candidate, last=last)
                    references.append(published["evidence"])
                phase = "review"
                continue
            if phase == "review":
                review = receipt
                if getattr(self.checks, "attest", None) is not None:
                    action = self._job(item, "attest", candidate, "review-submission", job["id"],
                                       published=published, review=receipt)
                    submitted = self._external(item, action, run)
                    if not submitted:
                        return view("held", "independent review readback", candidate=candidate, last=last)
                    last = submitted["evidence"]
                    references.append(last)
                    review = {**receipt, "evidence": last, "attested": True}
                phase = "test"
                continue
            if phase == "test" and _encode(job["packet"]["integration"]) != _encode(integration):
                if run:
                    self._cancel_unused_test(item, job["id"], "investigate")
                return view("held", "frozen integration evidence changed", candidate=candidate, last=last)
            # A passing harness can exercise only part of the frozen outcome.
            # Check coverage on every scan, including when consuming an owner reply.
            covered, missing = _covered_result(self.checks, job, receipt)
            if not covered:
                reason = "Verify required evidence for " + ", ".join(missing)
                timeline = self._investigation(item, job, reason)
                if missing and getattr(self.checks, "investigate", False):
                    return self._gap_view(item, job, receipt, missing, producers | {principal},
                                          revisions, review, run)
                return {**view("investigation", reason, candidate=candidate, last=last), **timeline}
            for action in ("provision", "investigate"):
                related, response = self._phase_record(item, action, "investigate", job["id"])
                if related and not _terminal(response):
                    return view("held", "investigation readback", candidate=candidate, last=last)
            if run:
                self._cancel_unused_test(item, job["id"], "investigate")
            last = covered
            if item["id"] in getattr(self.checks, "epic_children", {}):
                return view("verified", "review on epic", candidate=candidate, last=last)
            question = {
                "id": _key(item["id"], item["criterion"], candidate, self.config["generation"], last),
                "recommendation": "Accept the verified candidate",
                "tradeoff": "Review the candidate evidence",
                "waiting": "Acceptance remains open",
            }
            decision = self._decision(item, question, candidate, ("accept", "reject"))
            if decision == "accept":
                return view("accepted", "none", candidate=candidate, last=last, owner=self.config["human"])
            if decision in ("reject", "conflict"):
                return view("held", "rejected evidence" if decision == "reject" else "conflicting replies",
                            candidate=candidate, last=last, owner=self.config["human"])
            return view("acceptance", "human acceptance", candidate=candidate, last=last,
                        question=question, owner=self.config["human"])

    def _project(self, item, view):
        if view["state"] == "verified" or item.get("technical_complete"):
            return
        if any(not _terminal(receipt) or receipt["status"] != "pass"
               for _, receipt in self._records(item, "project", current=False)):
            return
        # Time is recorded only when the semantic projection changes.
        current = item.get("projection")
        if current is not None and all(current.get(key) == value for key, value in view.items()):
            return
        generation = [item["revision"], item["source"], view]
        intent = {
            "project": self.config["project"], "outcome": item["id"],
            "revision": item["revision"], "source": item["source"],
            "projection": {**view, "next_check": self.now + self.config["next_check_seconds"]},
        }
        if "next_check" in view:
            intent["projection"]["next_check"] = view["next_check"]
        job = self._job(item, "project", item["revision"], "tracker", generation, intent=intent)
        self._effect(job, lambda reserved: self.tracker.apply(reserved, reserved["packet"]["intent"]))

    def run(self, outcomes):
        self.recover()
        queued = getattr(self.checks, "queued", {})
        for item in sorted(outcomes.values(), key=lambda value: (
            value["id"] not in queued, queued.get(value["id"], 0), value["id"],
        )):
            self.current_item = item
            try:
                view = self._evaluation(item, run=True)
                if view["state"] == "open":
                    view = self._evaluation(item, run=False)
                self.report["outcomes"][item["id"]] = view
                projection = item.get("projection")
                next_check = (projection or {}).get("next_check")
                if (type(next_check) in (int, float) and self.now >= next_check
                        and projection.get("state") != "accepted"):
                    self.report["overdue"].append(item["id"])
                if item["authorized"] and not self._policy_held(item) and item["dependencies_ready"]:
                    self._project(item, view)
            except Exception:
                self._hold(item, "adapter or journal evidence unavailable")
                self.report["errors"].append(item["id"] + ": could not evaluate safely")


def scan_once(config, ledger, tracker, worker, checks, clock):
    """Reconcile once, then advance eligible outcomes under an exclusive scan lock."""
    _config(config, ledger)
    now = clock()
    if type(now) not in (int, float) or not math.isfinite(now) or now < 0:
        raise ValueError("invalid clock")
    report = {"project": config["project"], "watermark": None, "sent": [], "reconciled": [],
              "held": [], "errors": [], "overdue": [], "outcomes": {}}
    try:
        with ledger.scan_lock():
            page = deepcopy(tracker.read())
            outcomes = _snapshot(page, config)
            report["watermark"] = page["watermark"]
            if not _authorized(checks, config, page):
                report["errors"].append("project authorization or writer verification missing")
                return report
            cycle = _Cycle(config, ledger, tracker, worker, checks, now, report)
            cycle.run(outcomes)
            if cycle.closed_setups:
                report["closed_setups"] = sorted(cycle.closed_setups)
            if cycle.excluded_repairs:
                report["excluded_repairs"] = sorted(cycle.excluded_repairs)
    except (OSError, ValueError, TypeError, KeyError):
        report["errors"].append("scan unavailable or already running")
    return report
