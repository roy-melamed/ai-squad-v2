"""Settings: one TOML file per installation, secrets in separate files.

Nothing here is per ticket. A ticket is handed over in Jira, never by a settings change.
"""

import re
from dataclasses import dataclass, field, fields
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib


# The squad looks for a status by these names, best first. A project can name its own.
STATUSES = {
    "todo": ("To Do", "Open", "Backlog", "Selected for Development"),  # work may start from here
    "working": ("In Progress", "In Development", "Doing"),
    "ready": ("Code Review", "In Review", "Review"),                   # a finished part of an epic
    "review": ("Evidence Review", "In Review", "Review", "Code Review"),  # a person's turn
    "approved": ("Approved",),
    "done": ("Done", "Merged", "Closed", "Resolved", "Approved"),
    "released": ("Deployed to Production", "Released"),               # only after a deployment that worked
    "dropped": ("Removed from MVP", "Won't Do", "Cancelled", "Canceled"),  # nobody works on it any more
}

# Jira sorts each status into To Do, In Progress or Done, and its reports count by that. Approved may be either of the last two.
CATEGORIES = {"new": "To Do", "indeterminate": "In Progress", "done": "Done"}
BELONGS = {"todo": "new", "working": "indeterminate", "ready": "indeterminate", "review": "indeterminate", "done": "done",
           "released": "done", "dropped": "done"}


@dataclass(frozen=True)
class Jira:
    url: str                     # https://you.atlassian.net
    email: str
    token_file: str
    allowed: tuple[str, ...]     # Jira account ids that may hand over work and approve it
    label: str = "squad"         # prefix: squad-ready, squad-working, squad-review ...
    site: str = ""               # where people open tickets, if that isn't url
    status_ticket: str = ""      # a ticket of its own for alerts and an hourly sign of life

    def link(self, key: str) -> str:
        return f"{(self.site or self.url).rstrip('/')}/browse/{key}"


@dataclass(frozen=True)
class GitHub:
    app_id: int = 0              # a GitHub App (preferred) ...
    app_key_file: str = ""
    token_file: str = ""         # ... or a fine-grained token
    api: str = "https://api.github.com"
    git: str = "https://github.com"


@dataclass(frozen=True)
class Reviewer:
    """The agent that reviews finished changes, and the bot of its own it does that with."""
    agent: str                   # one of [agents]
    level: str = "standard"      # light, standard or heavy
    app_id: int = 0
    app_key_file: str = ""
    token_file: str = ""


@dataclass(frozen=True)
class Limits:
    usd_per_run: float = 2.0     # one call to an agent
    usd_per_ticket: float = 5.0
    usd_per_day: float = 20.0
    minutes_per_run: float = 20
    minutes_per_ticket: float = 60
    minutes_per_test: float = 15
    fix_rounds: int = 2          # times failing tests go back to the agent
    review_rounds: int = 2       # times the reviewing agent can send a change back
    min_free_gb: float = 3       # with less disk space than this, no work starts


@dataclass(frozen=True)
class Demo:
    """How to start the finished app, so that it can be tried in a browser before a person is asked."""
    start: str                   # starts the app in the project's own container, on 127.0.0.1
    port: int
    path: str = "/"              # answers once the app is ready
    visible: tuple[str, ...] = ("*",)   # changes to these files can be seen, so a person approves them
    api: tuple[str, ...] = ("*",)       # changes to these files can change what an API call returns, so they come with real calls
    beside: str = ""             # image of a database or the like, reached at 127.0.0.1 too
    beside_env: dict = field(default_factory=dict)
    wait: float = 90             # seconds until the app must answer
    update: str = ""             # run on the server afterwards, to bring the running demo up to date


@dataclass(frozen=True)
class Project:
    key: str                     # the Jira project key
    repo: str                    # owner/name
    image: str                   # container image with the language installed
    test: str                    # the project's own test command
    setup: str = "true"          # installs dependencies; runs on trusted code only
    base: str = "stage"
    protected: tuple[str, ...] = (".github/*", ".claude/*")
    statuses: dict = field(default_factory=dict)   # the project's own names, like {done = "Shipped"}
    merge_on_approval: bool = False                # an approval in Jira lets the squad merge into base
    agent_review: bool = False                     # an agent reviews, the squad merges, a person approves epics and what is labelled for it

    release: str = ""                              # with agent_review: what is approved goes on into this branch, like main
    deploy: str = ""                               # then run on the server, to bring that to production

    demo: Demo | None = None                       # with agent_review: finished work is tried before it counts

    def names(self, role: str) -> tuple[str, ...]:
        own = self.statuses.get(role)
        return STATUSES[role] if own is None else (own,) if isinstance(own, str) else tuple(own)

    def is_(self, role: str, status: str) -> bool:
        return status.casefold() in (name.casefold() for name in self.names(role))

    def pick(self, role: str, there: list[str]) -> str | None:
        """The best of the statuses that are there, or None."""
        have = {status.casefold(): status for status in there}
        return next((have[name.casefold()] for name in self.names(role) if name.casefold() in have), None)


@dataclass(frozen=True)
class Config:
    data: Path
    jira: Jira
    github: GitHub
    projects: dict[str, Project]
    agents: dict[str, dict]      # name -> that connector's own settings
    builders: tuple[str, ...]    # order in which agents are tried
    limits: Limits = field(default_factory=Limits)
    reviewer: Reviewer | None = None
    browser_image: str = "squad-browser"           # built from ops/browser.Dockerfile
    poll_seconds: int = 60
    workers: int = 1
    claim_seconds: int = 120
    alert_url: str = ""          # receives {"text": "..."}; Slack and similar accept it


def _build(cls, raw: dict, where: str, **extra):
    known = {f.name for f in fields(cls)}
    if unknown := set(raw) - known:
        raise ValueError(f"[{where}] has unknown settings: {', '.join(sorted(unknown))}")
    values = {k: tuple(v) if isinstance(v, list) else v for k, v in raw.items()}
    try:
        return cls(**values, **extra)
    except TypeError as error:
        raise ValueError(f"[{where}] {error}") from None


def load(path: str | Path) -> Config:
    raw = tomllib.loads(Path(path).read_text())
    if missing := {"data", "jira", "github"} - set(raw):
        raise ValueError(f"missing from the settings: {', '.join(sorted(missing))}")
    projects = {}
    for key, value in raw.pop("projects", {}).items():
        demo = {"demo": _build(Demo, value.pop("demo"), f"projects.{key}.demo")} if "demo" in value else {}
        projects[key] = _build(Project, value, f"projects.{key}", key=key, **demo)
    agents = raw.pop("agents", {})
    builders = tuple(agents.pop("builders", ()))
    config = _build(
        Config, {k: v for k, v in raw.items() if k not in ("jira", "github", "limits", "data", "reviewer")}, "top level",
        data=Path(raw["data"]), projects=projects, agents=agents, builders=builders,
        jira=_build(Jira, raw["jira"], "jira"), github=_build(GitHub, raw["github"], "github"),
        limits=_build(Limits, raw.get("limits", {}), "limits"),
        reviewer=_build(Reviewer, raw["reviewer"], "reviewer") if "reviewer" in raw else None)
    if not projects:
        raise ValueError("add at least one [projects.KEY]")
    if config.jira.url.startswith("https://api.atlassian.com") and not config.jira.site:
        raise ValueError("[jira] url is Jira's address for keys with scopes, so site must hold your own site's address")
    if config.jira.status_ticket and not re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", config.jira.status_ticket):
        raise ValueError("[jira] status_ticket must be a ticket key, like DEMO-7")
    for project in projects.values():
        if unknown := set(project.statuses) - set(STATUSES):
            raise ValueError(f"[projects.{project.key}.statuses] knows only {', '.join(STATUSES)}, not {', '.join(sorted(unknown))}")
        if project.demo and not project.agent_review:
            raise ValueError(f"[projects.{project.key}.demo] needs agent_review, because an agent tries the finished work")
        if project.release and (not project.agent_review or project.release == project.base):
            raise ValueError(f"[projects.{project.key}] release needs agent_review, and a branch other than base")
        if project.deploy and not project.release:
            raise ValueError(f"[projects.{project.key}] deploy needs release, because only that is brought to production")
        if project.agent_review and not config.reviewer:
            raise ValueError(f"[projects.{project.key}] agent_review needs a [reviewer]")
        if (project.merge_on_approval or project.agent_review) and project.base in ("main", "master"):
            raise ValueError(f"[projects.{project.key}] {'agent_review' if project.agent_review else 'merge_on_approval'} never works on {project.base}: set base to another branch, and release to {project.base}")
    if not config.jira.allowed:
        raise ValueError("[jira] allowed is empty, so nobody could start work")
    if not builders or set(builders) - set(agents):
        raise ValueError("[agents] builders must name agents that have their own section")
    if one := config.reviewer:
        if one.agent not in agents or one.level not in ("light", "standard", "heavy"):
            raise ValueError("[reviewer] agent must name an agent that has its own section, and level be light, standard or heavy")
        if not one.app_id and not one.token_file or one.app_id and one.app_id == config.github.app_id \
                or one.token_file and one.token_file == config.github.token_file:
            raise ValueError("[reviewer] needs a bot of its own, not the one that publishes")
    return config


def secret(path: str) -> str:
    """Read at every use, so a renewed key works without a restart."""
    return Path(path).read_text().strip()
