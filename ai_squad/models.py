"""Shared transport outcomes for recorded proposal adapters."""
from urllib.request import HTTPRedirectHandler


class Refused(Exception):
    """An explicit refusal, distinct from transport errors."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
