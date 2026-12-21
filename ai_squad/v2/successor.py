"""Verify a fresh assignment against a retired diagnostic or a frozen build with a verified defect."""

from hashlib import sha256
import os
from pathlib import Path

from .delivery import verified_rework
from .dispatch import digest
from .intake import _bytes, _hex, _material, _pinned
from .service import _decode, require


def verify(key, ref, binding, archives, archived_ack=None):
    plan = _decode(_pinned(ref, private=True))
    engine, route = binding["engine"], binding["jira"]["routes"][key]
    fields = {"project", "repository", "generation", "approval", "key", "issue", "prior_generation",
              "registry", "prior_binding", "history", "assessment", "retirement", "report",
              "revision", "criterion", "expected", "material"}
    correction = "failed_check" in plan
    if correction:
        fields.add("failed_check")
    require(set(plan) == fields and all(plan[k] == engine[k]
            for k in ("project", "repository", "generation", "approval"))
            and plan["key"] == key and plan["issue"] == route["id"]
            and all(plan[k] == route[k] for k in ("revision", "criterion", "expected"))
            and _hex(plan["revision"], 40) and _hex(plan["prior_generation"], 64)
            and key not in engine.get("diagnostics", []) and not route.get("blocked"),
            "crossed successor plan")
    project, generation = plan["project"], plan["prior_generation"]
    manifest, rows, holds = archives[generation]
    archive = _decode(_pinned(plan["registry"], private=True))
    previous = archive["projects"][project]
    old_engine, old_jira = previous["engine"], previous["jira"]
    old = old_jira["routes"][key]
    held_aliases = {name for name in manifest["holds"]
                    if previous.get("predecessor_issues", {}).get(name) == route["id"]}
    require(not held_aliases, "held predecessor identity")
    require(digest(previous) == plan["prior_binding"] == manifest["binding"]
            and digest([manifest, rows]) == plan["history"]
            and all(old_engine[k] == engine[k] for k in ("project", "repository", "approval"))
            and old_engine["generation"] == generation and generation != engine["generation"]
            and all(old_jira[k] == old_engine[k] for k in ("project", "repository", "generation"))
            and sum(other["id"] == old["id"] for other in old_jira["routes"].values()) == 1
            and previous["prd"] == binding["prd"] and previous["handover"] == binding["handover"]
            and all(previous[k] == binding[k] for k in ("predecessor", "checkpoint"))
            and old["id"] == route["id"] and (correction or key in old_engine["diagnostics"])
            and old["authorized"] is True and not old.get("blocked") and not old.get("question")
            and key not in manifest["holds"] and key not in previous["holds"]
            and key not in old_jira["holds"]
            and key in holds and key not in binding["holds"]
            and all(old_jira[k] == binding["jira"][k] for k in
                    ("site", "project_id", "agents", "human", "owners", "field")),
            "diagnostic authority changed")

    prd = _bytes(binding["prd"]["path"])
    require(sha256(prd).hexdigest() == engine["approval"]
            and plan["material"]["kind"] in ("criterion", "revision")
            and _material(plan, {**old, "instruction": old["expected"],
                                 "checkout": (None, old["revision"])}, prd),
            "missing substantive successor evidence")

    if correction:
        require(set(old_jira["routes"]) == {key} and key not in old_engine.get("diagnostics", [])
                and not previous.get("successors") and route == dict(old, revision=plan["revision"])
                and previous["epics"] == binding["epics"]
                and previous["acceptance"]["requirements"] == binding["acceptance"]["requirements"]
                and previous["acceptance"]["directory"] != binding["acceptance"]["directory"]
                and all(name in previous and name in binding for name in ("publication", "review_app", "stage"))
                and plan["material"]["kind"] == "revision", "changed correction scope")
        requirements = previous["acceptance"]["requirements"][key]
        markers = _frozen_gap(plan, rows, requirements, old_engine["coordinator"],
                              old_engine=old_engine, archived_ack=archived_ack)
        test, = [(j, r) for j, r in rows if j["action"] == "test"]
        scope = digest([engine["approval"], requirements, *test])
        directory = Path(previous["acceptance"]["directory"])
        require(directory.is_dir() and directory.resolve() == directory
                and not os.path.lexists(directory / (scope + ".json")), "previous coverage changed")
        return generation, dict(markers=markers, jira=_mapping(old_jira), issue=route["id"])

    local = {"freeze", "input", "investigation", "policy-hold", "decision"}
    require(all(job["action"] in local or (receipt and receipt["status"] in ("pass", "fail", "refused"))
                for job, receipt in rows), "unsettled previous generation")
    jobs = [(job, receipt) for job, receipt in rows if job["outcome"] == key]
    require({job["action"] for job, _ in jobs} <=
            {"freeze", "input", "investigation", "provision", "assess", "retire", "project"},
            "diagnostic contains other activity")
    require(all(job["project"] == project and job["criterion"] == old["criterion"]
                and job["packet"]["generation"] == generation
                and job["packet"]["repository"] == engine["repository"]
                and job["packet"]["input_revision"] == old["revision"]
                and (job["action"] in local or (receipt and all(receipt.get(k) == v for k, v in job.items())
                     and all(isinstance(receipt.get(k), str) and receipt[k].strip()
                             for k in ("native_id", "evidence")))) for job, receipt in jobs),
            "foreign or incomplete diagnostic journal")

    def one(action):
        records = [(job, receipt) for job, receipt in jobs if job["action"] == action]
        require(len(records) == 1, "ambiguous diagnostic lifecycle")
        return records[0]

    frozen, freeze_receipt = one("freeze")
    source, input_receipt = one("input")
    require(freeze_receipt is None and input_receipt is None
            and frozen["revision"] == frozen["packet"]["approval"] == engine["approval"]
            and frozen["packet"]["expected"] == old["expected"]
            and source["revision"] == old["revision"], "diagnostic scope changed")
    provision, started = one("provision")
    assess, assessed = one("assess")
    retire, retired = one("retire")
    investigation, _ = one("investigation")
    worker = assess["packet"]["binding"]
    require(started["status"] == retired["status"] == "pass" and assessed["status"] in ("pass", "fail")
            and started["binding"] == worker == retire["packet"]["binding"]
            and all(receipt[k] == worker[k] for receipt in (assessed, retired) for k in ("session", "lease"))
            and provision["packet"]["phase"] == assess["packet"]["phase"] == "assess"
            and assess["revision"] == retire["revision"] == old["revision"]
            and retire["packet"]["work"] == investigation["packet"]["work"] == assess["id"]
            and digest(assessed) == plan["assessment"] and digest(retired) == plan["retirement"],
            "diagnostic never retired or receipt changed")
    markers = []
    reports = [(job, receipt) for job, receipt in jobs if job["action"] == "project"]
    order = {job["id"]: index for index, (job, _) in enumerate(jobs)}
    for job, receipt in reports:
        intent = job["packet"]["intent"]
        projection = intent["projection"]
        require(receipt["status"] == "pass" and receipt["observed"] == intent
                and intent["project"] == project and intent["outcome"] == key
                and intent["revision"] == old["revision"] and projection["candidate"] == old["revision"]
                and projection["question"] is None and projection["state"] in ("open", "active", "investigation"),
                "diagnostic projection never verified")
        markers.append(dict(id=receipt["native_id"], evidence=receipt["evidence"],
                            token=digest(job), projection=projection))
    require(markers and len({marker["id"] for marker in markers}) == len(markers)
            and sorted(order[job["id"]] for job in (provision, assess, retire, investigation, reports[-1][0]))
            == [order[job["id"]] for job in (provision, assess, retire, investigation, reports[-1][0])],
            "missing or duplicate diagnostic reports")
    tail = markers[-1]["projection"]
    reason = f'diagnostic {assessed["status"]}: technical follow-up'
    require(digest(reports[-1][1]) == plan["report"] and tail["state"] == "investigation"
            and tail["next_action"] == investigation["packet"]["reason"] == reason
            and tail["owner"] == investigation["packet"]["owner"] == old_engine["coordinator"]
            and tail["last_result"] == assessed["evidence"]
            and all(tail[k] == investigation["packet"][k] for k in ("next_check", "deadline")),
            "final diagnostic report changed")
    return generation, dict(markers=markers, jira=_mapping(old_jira), issue=route["id"])


def _mapping(jira):
    return {k: jira[k] for k in ("roles", "states", "active_by_phase", "queued_by_phase") if k in jira}


def _closed_repair(plan, rows, engine, archived_ack):
    """Recognize exactly one previously superseded local repair. Never infer closure from age."""
    received = [i for i, (_, r) in enumerate(rows) if r and r["status"] == "received"]
    if not received:
        return None
    require(len(received) == 1 and engine and archived_ack, "unresolved acknowledgment")
    index, = received
    job, receipt = rows[index]
    key = plan["key"]
    pin = engine.get("local_rework", {}).get(key)
    require(pin and job["action"] == "repair" and job["packet"]["attempt"] == 1
            and job["revision"] == job["packet"]["input_revision"]
            and "candidate" not in receipt, "unexpected acknowledgment")
    require(verified_rework(engine, key, rows, lambda j, r: archived_ack(plan["prior_generation"], j, r))
            == job["id"], "unverified repair retirement")
    repairs = [(i, j) for i, (j, _) in enumerate(rows) if j["action"] == "repair"]
    require(len(repairs) >= 2 and repairs[0][0] == index
            and repairs[1][1]["packet"]["attempt"] == 2
            and "local-rework/" + pin in repairs[1][1]["packet"]["references"]
            and any(j["action"] == "investigation" and j["packet"]["work"] == job["id"]
                    and j["packet"]["reason"] == "acknowledged worker stalled"
                    for j, _ in rows[index + 1:repairs[1][0]]), "unverified replacement")
    return index


def _frozen_gap(plan, rows, requirements, coordinator, *, old_engine=None, archived_ack=None):
    """A single correction starts at the verified merge, never at a failed or uncertain publication."""
    frozen = plan["revision"]
    failure = _decode(_pinned(plan["failed_check"], private=True))
    require(failure["revision"] == frozen and failure["issue"] == plan["issue"]
            and failure["status"] == "fail" and failure["check"] in requirements
            and _pinned(failure["observation"], private=True).strip(), "missing failure observation")
    closed = _closed_repair(plan, rows, old_engine, archived_ack)
    actions = {}
    workers, retired, provisions = {}, {}, {}
    markers = []
    for i, (job, result) in enumerate(rows):
        op, packet = job["action"], job["packet"]
        require(job["outcome"] == plan["key"] and job["project"] == plan["project"]
                and job["criterion"] == plan["criterion"] and packet["repository"] == plan["repository"]
                and packet["generation"] == plan["prior_generation"] and packet["operation"] == op,
                "foreign operation")
        actions.setdefault(op, []).append((i, job, result))
        if op in ("freeze", "input", "investigation"):
            require(result is None, "unexpected local receipt")
            continue
        require(result and all(result[k] == v for k, v in job.items())
                and result["status"] in (("received",) if i == closed else (
                    ("pass", "fail") if op in ("assess", "review") else ("pass",)))
                and result["native_id"] and result["evidence"], "unsettled operation")
        if op == "project":
            intent = packet["intent"]
            view = intent["projection"]
            require(result["observed"] == intent and intent["project"] == plan["project"]
                    and intent["outcome"] == plan["key"] and intent["revision"] == packet["input_revision"]
                    and view["question"] is None and view["state"] in ("open", "active", "held", "investigation"),
                    "unverified report")
            markers.append(dict(id=result["native_id"], evidence=result["evidence"],
                                token=digest(job), projection=view))
        elif op == "provision":
            lease = result["binding"]["lease"]
            require(lease not in provisions, "ambiguous lease")
            provisions[lease] = result["binding"]
        elif op == "retire":
            work = packet["work"]
            require(work in workers and work not in retired and packet["binding"] == workers[work]
                    and all(result[k] == workers[work][k] for k in ("lease", "session")), "unmatched retirement")
            retired[work] = result
        elif op in ("assess", "repair", "review", "test", "investigate"):
            binding = packet["binding"]
            require(job["id"] not in workers and provisions.pop(binding["lease"]) == binding
                    and all(result[k] == binding[k] for k in ("lease", "session")), "unmatched work")
            if i != closed:
                workers[job["id"]] = binding
            else:
                require(sum(j["id"] == job["id"] for j, _ in rows) == 1
                        and sum(j["action"] == "provision" and r["binding"]["lease"] == binding["lease"]
                                for j, r in rows) == 1, "ambiguous closed repair")
        else:
            require(op in ("publish", "attest", "stage"), "unexpected history")
    require(not provisions and workers.keys() == retired.keys(), "unretired operation")
    (_, source, _), = actions["input"]
    (_, freeze, _), = actions["freeze"]
    (a, _, attest), = actions["attest"]
    (s, stage_job, stage), = actions["stage"]
    (t, test_job, test), = actions["test"]
    (g, gap_job, gap), = actions["investigate"]
    report_index, _, report = actions["project"][-1]
    base = stage["baseline"]
    head = stage["revision"]
    repair_index, _, repair = actions["repair"][-1]
    pub_index, _, published = actions["publish"][-1]
    _, _, reviewed = actions["review"][-1]
    proof = test_job["packet"]["integration"]
    manifest = proof["manifest"]
    require(source["revision"] == base and freeze["revision"] == freeze["packet"]["approval"] == plan["approval"]
            and freeze["packet"]["expected"] == plan["expected"]
            and all(j["packet"]["input_revision"] == base for j, _ in rows)
            and repair_index < pub_index < actions["review"][-1][0] < a < s < t < g < report_index
            and published["packet"]["repair"] == repair and repair["candidate"] == head
            and str(manifest["pull"]) == published["native_id"]
            and len({r["packet"]["binding"]["principal"] for r in (repair, reviewed, test, gap)}) == 4
            and attest["packet"]["published"] == published and attest["packet"]["review"] == reviewed
            and reviewed["status"] == "pass" and reviewed["revision"] == published["revision"] == head
            and stage_job["packet"]["review"] == dict(reviewed, attested=True, evidence=attest["evidence"])
            and stage["protected"] is stage["verified"] is proof["verified"] is proof["protected"] is True
            and proof["checks"] == "pass" and proof["digest"] == stage["digest"] == digest(manifest)
            and manifest["review"]["state"] == "APPROVED" and str(manifest["review"]["id"]) == attest["native_id"]
            and manifest["head"] == proof["revision"] == head and manifest["baseline"] == proof["baseline"] == base
            and manifest["frozen"] == stage["native_id"] == proof["frozen"] == test["revision"] == frozen
            and manifest["branch"] == "stage", "changed integration")
    question = gap_job["packet"]["gap"]
    tail = markers[-1]["projection"]
    require(gap_job["packet"]["coverage_scope"] == digest([plan["approval"], requirements, test_job, test])
            and question["source"] == test_job["id"] and failure["check"] in question["missing"]
            and gap_job["revision"] == frozen and gap_job["packet"]["integration"] == proof
            and digest(gap) == plan["assessment"] and digest(retired[gap_job["id"]]) == plan["retirement"]
            and digest(report) == plan["report"] and len({m["id"] for m in markers}) == len(markers)
            and tail["candidate"] == frozen and tail["state"] == "held" and tail["owner"] == coordinator
            and tail["last_result"] == gap["evidence"], "missing frozen gap report")
    return markers
