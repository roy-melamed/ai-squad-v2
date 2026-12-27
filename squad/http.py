"""JSON over HTTP, with failures sorted into 'could not check' and 'was refused'."""

import http.client
import json
import urllib.error
import urllib.request
import uuid

from .errors import Rejected, Unavailable


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):  # a redirect could carry our key elsewhere
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def moved(url: str, headers: dict, timeout: float = 30) -> str:
    """The address that this one points to, or nothing. Our key doesn't follow it there."""
    if not url.startswith(("https://", "http://127.0.0.1:")):
        raise ValueError(f"refusing to send a key over plain HTTP: {url}")
    try:
        with _opener.open(urllib.request.Request(url, None, {"User-Agent": "ai-squad", **headers}), timeout=timeout):
            return ""
    except urllib.error.HTTPError as error:
        return error.headers.get("Location") or "" if 300 <= error.code < 400 else ""
    except (OSError, ValueError, http.client.HTTPException):
        return ""


def call(method: str, url: str, headers: dict, body=None, timeout: float = 30, read: bool = True,
         file: tuple[str, bytes] | None = None):
    """Return the decoded answer (or nothing, with read=False). Raise Unavailable or Rejected."""
    if not url.startswith(("https://", "http://127.0.0.1:")):
        raise ValueError(f"refusing to send a key over plain HTTP: {url}")
    data = None if body is None else json.dumps(body).encode()
    headers = {"Accept": "application/json", "User-Agent": "ai-squad", **headers}
    if file:
        name, content = file  # a name of our own making, so there is nothing in it to escape
        edge = uuid.uuid4().hex
        data = f'--{edge}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n' \
               'Content-Type: image/jpeg\r\n\r\n'.encode() + content + f"\r\n--{edge}--\r\n".encode()
        headers["Content-Type"] = f"multipart/form-data; boundary={edge}"
    elif data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data, headers, method=method)
    where = f"{method} {url.split('?')[0]}" if read else method  # an alert address is itself a secret
    try:
        with _opener.open(request, timeout=timeout) as response:
            text = response.read()
        return json.loads(text) if text and read else None
    except urllib.error.HTTPError as error:
        try:
            detail = " ".join(error.read(500).decode("utf-8", "replace").split()) if read else ""
        except (OSError, http.client.HTTPException):
            detail = ""
        # 401, 403 and 429 are about our key or our speed, never about the ticket. A 3xx is a moved address.
        if error.code < 400 or error.code >= 500 or error.code in (401, 403, 408, 429):
            raise Unavailable(f"{where} answered {error.code}" + (f": {detail[:300]}" if detail else ""), error.code) from None
        detail = detail or "no explanation"
        raise Rejected(error.code, f"{where}: {detail}") from None
    except (OSError, ValueError, http.client.HTTPException) as error:  # network trouble, cut short, or not JSON
        raise Unavailable(f"{where} failed: {error}") from None
