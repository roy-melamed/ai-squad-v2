"""Generation-scoped links to work that predates the publisher."""
from .adoption import verify
from .integration import _require


def validate(binding):
    pins = binding["adoptions"]
    _require(isinstance(pins, dict) and pins and "review_app" in binding
             and "publication" in binding and "stage" in binding)
    reviewer = binding["review_app"]["principal"]
    _require({profile["principal"] for profile in binding["worker"]["profiles"]
              if "review" in profile["capabilities"]} == {reviewer})
    numbers, heads = set(), set()
    for key, pin in pins.items():
        _require(set(pin) == {"pull", "author_principal"})
        route, author = pin["pull"], pin["author_principal"]
        # Preserve the existing publication and review gates for subsequent repairs.
        repair = binding["publication"]["routes"][key]
        _require(isinstance(author, str) and author and author.strip() == author and author.isprintable()
                 and route["principal"] == reviewer and reviewer not in (author, repair["principal"])
                 and route["author"] != binding["publication"]["author"]
                 and route["author"] not in binding["github"]["reviewers"].values()
                 and route["base"] == repair["base"] and route["criterion"] == repair["criterion"]
                 and route["head"] not in heads and route["number"] not in numbers)
        heads.add(route["head"])
        numbers.add(route["number"])


class ExistingChanges:
    """Provide a portable starting candidate and a read-only preflight to the engine."""

    def __init__(self, github, pins):
        self.github, self.pins = github, pins

    def candidate(self, key):
        if key not in self.pins:
            return None
        pin = self.pins[key]
        route = pin["pull"]
        url = f'https://github.com/{self.github.policy["repository"]}/pull/{route["number"]}'
        return dict(base=route["base"], criterion=route["criterion"], revision=route["head"],
                    author=pin["author_principal"], reference=url)

    def current(self, key, candidate):
        try:
            return (self.candidate(key) == candidate
                    and verify(self.github, self.pins[key]["pull"]) == candidate["reference"])
        except ValueError:
            return False


def target(github, pins, job, review, *, merged=False):
    pin = pins.get(job["outcome"])
    if pin is None or job["revision"] != pin["pull"]["head"]:
        return None
    route = pin["pull"]
    packet = review["packet"]
    _require(job["criterion"] == route["criterion"] and job["packet"]["input_revision"] == route["base"]
             and packet["attempt"] == 0 and pin["author_principal"] in packet["exclude"]
             and packet["binding"]["principal"] == route["principal"] != pin["author_principal"])
    url = verify(github, route, merged=merged)
    _require(url in packet["references"])
    return route, url
