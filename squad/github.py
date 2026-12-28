"""GitHub: a short-lived key for one repository, and pull requests."""

import base64
import json
import subprocess
import time
from urllib.parse import quote

from . import http
from .config import GitHub as Settings, secret
from .errors import NeedsPerson, Rejected, Unavailable


def _b64(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


class GitHub:
    def __init__(self, settings: Settings):
        self.s = settings
        self._keys: dict[str, tuple[str, float]] = {}

    def key(self, repo: str) -> str:
        """A key that works for this repository only and expires within the hour."""
        if not self.s.app_id:
            return secret(self.s.token_file)
        key, until = self._keys.get(repo, ("", 0))
        if time.time() > until:
            app = {"Authorization": f"Bearer {self._app_proof()}"}
            place = _look("GET", f"{self.s.api}/repos/{repo}/installation", app)
            answer = _look("POST", f"{self.s.api}/app/installations/{place['id']}/access_tokens", app, {
                "repositories": [repo.split("/")[1]],
                "permissions": {"contents": "write", "pull_requests": "write"}})
            key = answer["token"]
            self._keys[repo] = key, time.time() + 50 * 60
        return key

    def _app_proof(self) -> str:
        """Sign in as the app. Python has no RSA built in, so openssl does the signing."""
        now = int(time.time())
        text = _b64(b'{"alg":"RS256","typ":"JWT"}') + b"." + _b64(json.dumps(
            {"iat": now - 60, "exp": now + 540, "iss": str(self.s.app_id)}).encode())
        done = subprocess.run(["openssl", "dgst", "-sha256", "-sign", self.s.app_key_file],
                              input=text, capture_output=True)
        if done.returncode:
            raise Unavailable("could not sign in as the GitHub App: openssl refused its key file")
        return (text + b"." + _b64(done.stdout)).decode()

    def _call(self, method: str, repo: str, path: str, body=None):
        return _look(method, f"{self.s.api}/repos/{repo}/{path}", {"Authorization": f"Bearer {self.key(repo)}"}, body)

    def find_pull(self, repo: str, branch: str) -> dict | None:
        owner = repo.split("/")[0]
        found = self._call("GET", repo, f"pulls?state=all&head={quote(f'{owner}:{branch}')}")
        return _pull(found[0]) if found else None

    def open_pull(self, repo: str, branch: str, base: str, title: str, body: str) -> dict:
        try:
            return _pull(self._call("POST", repo, "pulls",
                                    {"title": title, "head": branch, "base": base, "body": body}))
        except Rejected as error:
            raise NeedsPerson(f"GitHub would not open the pull request. {error}") from None

    def edit_pull(self, repo: str, number: int, body: str) -> None:
        self._call("PATCH", repo, f"pulls/{number}", {"body": body})

    def close_pull(self, repo: str, number: int) -> None:
        self._call("PATCH", repo, f"pulls/{number}", {"state": "closed"})

    def pull(self, repo: str, number: int) -> dict:
        """Its state (open, merged or closed), what it holds, where it goes, and GitHub's word on merging it."""
        raw = self._call("GET", repo, f"pulls/{number}")
        return {"state": "merged" if raw.get("merged") else raw["state"], "head": raw["head"]["sha"],
                "base": raw["base"]["ref"], "merging": raw.get("mergeable_state") or "unknown"}

    def find_review(self, repo: str, number: int, commit: str, good: bool) -> dict | None:
        """Our own review of exactly this commit, if it is already there."""
        ours = [review for review in self._call("GET", repo, f"pulls/{number}/reviews?per_page=100")
                if review["commit_id"] == commit and _signature(commit) in (review.get("body") or "")]
        same = ours and ours[-1]["state"] == ("APPROVED" if good else "CHANGES_REQUESTED")  # only the last one counts
        return {"id": ours[-1]["id"]} if same else None

    def add_review(self, repo: str, number: int, commit: str, good: bool, text: str) -> dict:
        try:
            return {"id": self._call("POST", repo, f"pulls/{number}/reviews", {
                "commit_id": commit, "event": "APPROVE" if good else "REQUEST_CHANGES",
                "body": f"{text}\n\n{_signature(commit)}"})["id"]}
        except Rejected as error:
            raise NeedsPerson(f"GitHub would not take the reviewing agent's verdict. {error}") from None

    def merge(self, repo: str, number: int, commit: str) -> None:
        """Merge exactly this commit. GitHub refuses if the pull request holds another one by now."""
        self._call("PUT", repo, f"pulls/{number}/merge", {"sha": commit, "merge_method": "merge"})


def _signature(commit: str) -> str:
    return f"Reviewed by the AI squad's reviewing agent, commit {commit}"


def _look(method: str, url: str, headers: dict, body=None):
    """GitHub answers 404 when our access is missing, so a 404 proves nothing about the thing we asked for."""
    try:
        return http.call(method, url, headers, body)
    except Rejected as error:
        if error.status == 404:
            raise Unavailable(str(error)) from None
        raise


def _pull(raw: dict) -> dict:
    return {"url": raw["html_url"], "number": raw["number"]}
