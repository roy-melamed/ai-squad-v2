"""What the service asks of any coding agent, whoever makes it.

To add a provider, write one class with a name and a run() method that turns the
provider's answer into a Result, and list it in connect(). The engine knows only
the types in this file.
"""

import threading
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Protocol


LEVELS = ("light", "standard", "heavy")


class Outcome(Enum):
    DONE = "done"            # files were changed as asked
    QUESTION = "question"    # the ticket leaves something open; text holds the question
    LIMIT = "limit"          # usage limit; retry_at says when it resets, if known
    OUTAGE = "outage"        # the provider is down or overloaded
    SIGN_IN = "sign-in"      # the key or plan sign-in no longer works, or there is no credit
    REFUSED = "refused"      # the model declined the task
    TIMEOUT = "timeout"      # stopped at the time limit
    BUDGET = "budget"        # stopped at the cost limit
    BROKEN = "broken"        # it ended without an answer we can use


@dataclass(frozen=True)
class Task:
    name: str                # safe to use in a container name
    prompt: str
    folder: Path             # a plain copy of the project; changes are made in place
    usd: float
    seconds: float
    level: str = "standard"   # how hard the work is: one of LEVELS. The connector picks the model
    review: bool = False     # only look, and return DONE with approved set and the reasons as text
    tour: bool = False       # only look, and return DONE with the steps for a browser in tour
    # For whoever watches, and optional. live(steps) returns a function that takes the agent's output as bytes, in
    # pieces of any size, and never waits. steps(line) turns one line into pairs like ("reads", "app.py") or ("says", ...).
    live: Callable = lambda steps: None


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    text: str = ""           # summary, question or error, depending on the outcome
    how_to_try: str = ""
    delete: tuple[str, ...] = field(default=())   # files the agent wants removed
    cost_usd: float | None = None                 # None when the provider didn't say
    retry_at: float | None = None
    approved: bool | None = None                  # only for a review
    tour: tuple[dict, ...] = ()                   # only for a tour: steps with do, on and text


class Agent(Protocol):
    name: str

    # On cancel, or when the squad stops, end the agent and raise Stopping. Give it the most that the agent can have
    # cost by then, if you can find out. Otherwise the run counts with its whole limit, task.usd.
    def run(self, task: Task, cancel: threading.Event) -> Result: ...

    # Optional: check_key() -> str looks at the agent's key file without using it. It raises
    # Unavailable if the key can't work, and returns what stays uncertain.


def connect(name: str, settings: dict, docker) -> Agent:
    from .claude import Claude
    kinds = {"claude": Claude}
    kind = settings.get("kind", name)
    if kind not in kinds:
        raise ValueError(f"no connector for {kind!r}; there is one for: {', '.join(kinds)}")
    return kinds[kind](name, settings, docker)
