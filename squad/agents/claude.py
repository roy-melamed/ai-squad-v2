"""Claude Code, run without a person: `claude -p` inside its own container.

Claude gets tools to read, search and edit files, and nothing else: no shell and
no web. A ticket is text from outside, so if one talks Claude into something, the
worst it can do is write a bad change, which the tests and your review then see.
"""

import json
import os
import re
import threading

from ..config import secret
from ..errors import Unavailable
from . import Outcome, Result, Task

ANSWER = {
    "type": "object",
    "properties": {
        "status": {"enum": ["done", "question"]},
        "summary": {"type": "string", "description": "What changed and why, in two to four plain sentences"},
        "how_to_try": {"type": "string", "description": "How a person can see the change working"},
        "question": {"type": "string", "description": "Only with status question: the one thing you need answered"},
        "delete": {"type": "array", "items": {"type": "string"}, "description": "Files to remove, relative paths"},
    },
    "required": ["status", "summary"],
}

VERDICT = {
    "type": "object",
    "properties": {
        "verdict": {"enum": ["approve", "change"]},
        "reasons": {"type": "string", "description": "With approve: what you checked, in two to four plain sentences. "
                                                     "With change: each thing that must change, where, and why"},
    },
    "required": ["verdict", "reasons"],
}


class Claude:
    def __init__(self, name: str, settings: dict, docker):
        self.name, self.docker = name, docker
        self.image = settings.get("image", "squad-claude")
        standard = {"model": settings.get("model", "sonnet"), "effort": settings.get("effort", "")}
        self.levels = {"light": {"model": "haiku"} | settings.get("light", {}), "standard": standard,
                       "heavy": {"model": "opus"} | settings.get("heavy", {})}
        self.key_file = settings["key_file"]
        # "plan": a token from `claude setup-token`, which uses the plan's limits.
        # "api": a key from the Claude Console, which is billed per use.
        self.variable = {"plan": "CLAUDE_CODE_OAUTH_TOKEN", "api": "ANTHROPIC_API_KEY"}[settings["pay_with"]]
        self.options = settings.get("docker_options", [])

    def check_key(self) -> str:
        try:
            key = secret(self.key_file)
        except (OSError, UnicodeDecodeError) as error:
            raise Unavailable(f"can't read the key file {self.key_file}: {type(error).__name__}") from None
        right, wrong = ("sk-ant-oat", "sk-ant-api") if self.variable == "CLAUDE_CODE_OAUTH_TOKEN" else ("sk-ant-api", "sk-ant-oat")
        if not key or key.split() != [key]:
            raise Unavailable(f"{self.key_file} must hold one key and nothing else")
        if key.startswith(wrong):
            raise Unavailable(f"{self.key_file} holds the other kind of key than pay_with says")
        return "" if key.startswith(right) else f"{self.key_file} doesn't start with {right}, as such keys do today"

    def command(self, usd: float, level: str = "standard", review: bool = False) -> list[str]:
        choice = self.levels[level]
        effort = ["--effort", choice["effort"]] if choice.get("effort") else []
        return ["claude", "-p", "--output-format", "stream-json", "--verbose",
                "--restricted", "--strict-mcp-config", "--tools", "Read,Glob,Grep" if review else "Read,Edit,Write,Glob,Grep",
                "--permission-mode", "acceptEdits", "--permission-prompts", "none",
                "--no-session-persistence", "--model", choice["model"], *effort,
                "--max-budget-usd", f"{usd:.2f}", "--json-schema", json.dumps(VERDICT if review else ANSWER)]

    def run(self, task: Task, cancel: threading.Event) -> Result:
        prompt = task.folder.parent / "prompt.txt"  # beside the project, not in it
        prompt.write_text(task.prompt)
        options = ["-i", "--rm", "--cap-drop", "ALL", "--read-only", "--tmpfs", "/tmp:exec",
                   "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{task.folder}:/work{':ro' if task.review else ''}", "-w", "/work",
                   "-e", self.variable, "-e", "HOME=/tmp", "-e", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1",
                   *self.options, self.image]
        with prompt.open("rb") as stdin:
            done = self.docker.run(self.docker.name("agent", task.name), options,
                                   self.command(task.usd, task.level, task.review), task.seconds, stdin, {self.variable: secret(self.key_file)}, cancel)
        if done.timed_out:
            return Result(Outcome.TIMEOUT, f"Claude was still working after {task.seconds / 60:.0f} minutes")
        return read(done.output)


def read(output: str) -> Result:
    """Turn Claude Code's stream of JSON lines into a Result."""
    final, retry_at = None, None
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue  # a warning, or a line cut off at the start of the kept output
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result":
            final = event
        elif event.get("type") == "rate_limit_event" and event["rate_limit_info"].get("status") == "rejected":
            retry_at = event["rate_limit_info"].get("resetsAt")
    if final is None:
        return Result(Outcome.BROKEN, f"Claude Code ended without a result: {output.strip()[-300:]}")

    text = final.get("result") or "; ".join(final.get("errors") or ()) or final.get("subtype", "")
    cost = final.get("total_cost_usd")
    if final.get("subtype") == "error_max_budget_usd":
        return Result(Outcome.BUDGET, text, cost_usd=cost)
    if final.get("stop_reason") == "refusal":
        return Result(Outcome.REFUSED, text, cost_usd=cost)
    if final.get("is_error"):
        return Result(_failure(final.get("api_error_status"), text), text, cost_usd=cost, retry_at=retry_at)

    answer = final.get("structured_output")
    if not isinstance(answer, dict):
        return Result(Outcome.BROKEN, f"Claude gave no structured answer: {text[-300:]}", cost_usd=cost)
    if "verdict" in answer:
        return Result(Outcome.DONE, answer["reasons"], cost_usd=cost, approved=answer["verdict"] == "approve")
    if answer["status"] == "question":
        return Result(Outcome.QUESTION, answer.get("question") or answer["summary"], cost_usd=cost)
    return Result(Outcome.DONE, answer["summary"], answer.get("how_to_try", ""),
                  tuple(answer.get("delete", ())), cost)


def _failure(status: int | None, text: str) -> Outcome:
    """Sort a failed request. The HTTP status decides; the wording only helps where there is none."""
    if re.search(r"credit balance|not logged in|run /login|invalid api key|token (has )?(expired|been revoked)", text, re.I):
        return Outcome.SIGN_IN
    if status in (401, 403):
        return Outcome.SIGN_IN
    if status == 429 or re.search(r"hit your .*limit", text, re.I):
        return Outcome.LIMIT
    if status and status >= 500 or re.search(r"unable to connect|network|timed? ?out", text, re.I):
        return Outcome.OUTAGE
    return Outcome.BROKEN
