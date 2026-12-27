"""The five ways a step can end early. The engine decides what each one means."""


class Unavailable(Exception):
    """We could not find out. Says nothing about the ticket, so wait and look again.

    The earlier version treated a failed read as a failed check and pulled finished
    tickets out of review. Keeping the two apart is the most important rule in this service.
    """

    def __init__(self, message: str = "", status: int = 0):
        super().__init__(message)
        self.status = status  # the HTTP answer, if there was one


class Rejected(Exception):
    """The other side understood the request and said no (an HTTP 4xx)."""

    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


class NeedsPerson(Exception):
    """Only a person can move this ticket on. The message is shown in Jira."""


class LostClaim(Exception):
    """Another worker holds this ticket now. Stop without touching anything."""


class Stopping(Exception):
    """The service is shutting down. Hand the ticket back and leave."""

    def __init__(self, output: str = "", cost_usd: float | None = None):
        super().__init__("stopped")
        self.output = output       # what a container printed until then
        self.cost_usd = cost_usd   # the most that a cut-off agent can have cost. None if nobody knows
