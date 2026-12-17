"""Verify a fresh assignment against one retired, reported diagnostic."""

from hashlib import sha256

from .dispatch import digest
from .intake import _bytes, _hex, _material, _pinned
from .service import _decode, require


def verify(key, ref, binding, archives):
    plan = _decode(_pinned(ref, private=True))
    engine, route = binding["engine"], binding["jira"]["routes"][key]
    fields = {"project", "repository", "generation", "approval", "key", "issue", "prior_generation",
              "registry", "prior_binding", "history", "assessment", "retirement", "report",
              "revision", "criterion", "expected", "material"}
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
            and old["id"] == route["id"] and key in old_engine["diagnostics"]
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
    projection_mapping = {k: old_jira[k] for k in ("roles", "states", "active_by_phase", "queued_by_phase") if k in old_jira}
    return generation, dict(markers=markers, jira=projection_mapping, issue=route["id"])
