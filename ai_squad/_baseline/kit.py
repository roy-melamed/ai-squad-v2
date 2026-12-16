"""Opt-in project copies of the portable role and skill files."""
import json
from pathlib import Path


AGENTS = ("michael", "jim", "dwight", "ryan", "pam", "product-manager")
SKILLS = ("squad-it", "product-discovery", "reconcile-handoff")
TEMPLATES = ("AGENTS.md", "PRD.md", "brief.md", "requirements.md", "design.md", "evidence.md",
             "integrations.json")
FILES = {
    **{f"agents/{name}.md": f"agents/{name}.md" for name in AGENTS},
    **{f"skills/{name}/SKILL.md": f"skills/{name}/SKILL.md" for name in SKILLS},
    **{f"templates/{name}": f"templates/{name}" for name in TEMPLATES},
    "team.json": "templates/team.json",
    "project.json": "templates/project.json",
}


def read_kit(source):
    """Read only the distributed assets, before creating any project state."""
    source = Path(source)
    files = {}
    for target, relative in FILES.items():
        path = source / relative
        data = path.read_text(encoding="utf8")
        if not data.strip():
            raise ValueError(f"empty kit file: {relative}")
        if path.suffix == ".json" and not isinstance(json.loads(data), dict):
            raise ValueError(f"expected an object in {relative}")
        files[target] = data
    return files


def worker_prompts(folder, profiles, instructions):
    """Only the assigned role goes to a worker. Keep integration bindings local."""
    if not isinstance(profiles, dict) or profiles.keys() != instructions.keys():
        raise ValueError("configure a profile for every workflow phase")
    project = json.loads((folder / "project.json").read_text(encoding="utf8"))
    if not isinstance(project, dict) or not isinstance(project.get("name"), str) or not project["name"].strip():
        raise ValueError("project.json needs a project name")
    agreement = (folder / "templates" / "AGENTS.md").read_text(encoding="utf8").strip()
    if not agreement:
        raise ValueError("empty working agreement")
    prompts = {}
    for phase, filename in profiles.items():
        if filename not in {f"{agent}.md" for agent in AGENTS}:
            raise ValueError(f"unknown profile for {phase}")
        role = (folder / "agents" / filename).read_text(encoding="utf8").strip()
        if not role:
            raise ValueError(f"empty profile for {phase}")
        prompts[phase] = "\n\n".join((
            agreement, role, "## Project context", json.dumps(project, ensure_ascii=False),
            f"## Current assignment ({phase})", instructions[phase],
        ))
    return prompts
