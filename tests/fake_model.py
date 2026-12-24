"""A stand-in for Anthropic's model service, so the real Claude Code program can be tested for free.

It answers in the format of the streaming Messages API. The key it accepts is made up.
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ERRORS = {
    "401": (401, "authentication_error", "invalid x-api-key"),
    "credit": (400, "invalid_request_error", "Your credit balance is too low to access the Anthropic API."),
    "overloaded": (529, "overloaded_error", "Overloaded"),
    "limit": (429, "rate_limit_error", "This request would exceed your rate limit."),
}


class FakeModel:
    """mode is "work", "refuse", "loop", "hang" or a name from ERRORS. In "work" it plays the given tool calls."""

    def __init__(self, mode, calls=(), resets_at=None):
        self.requests, self.mode = [], mode
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self._json(404, {}, {})

            do_HEAD = do_GET

            def _json(self, status, answer, headers):
                data = json.dumps(answer).encode()
                self.send_response(status)
                for name, value in {"Content-Type": "application/json", "Content-Length": str(len(data)), **headers}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                mode = outer.mode
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(body)
                if mode in ERRORS:
                    status, kind, text = ERRORS[mode]
                    headers = {}
                    if resets_at:
                        headers = {f"anthropic-ratelimit-unified-{name}": value for name, value in {
                            "status": "rejected", "reset": str(resets_at), "representative-claim": "five_hour",
                            "5h-status": "rejected", "5h-reset": str(resets_at)}.items()}
                    return self._json(status, {"type": "error", "error": {"type": kind, "message": text}}, headers)
                if mode == "hang":
                    time.sleep(30)
                turn = sum(message["role"] == "assistant" for message in body["messages"])
                if mode == "refuse":
                    call, stop = None, "refusal"
                elif mode == "loop":
                    call, stop = ("Glob", {"pattern": f"*{turn}"}), "tool_use"
                else:
                    call, stop = (calls[turn], "tool_use") if turn < len(calls) else (None, "end_turn")
                self._stream(body["model"], call, stop)

            def _stream(self, model, call, stop):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()

                def event(kind, **data):
                    self.wfile.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode())
                number = len(outer.requests)
                event("message_start", message={
                    "id": f"msg_{number}", "type": "message", "role": "assistant", "model": model, "content": [],
                    "stop_reason": None, "usage": {"input_tokens": 50_000, "output_tokens": 1}})
                if call:
                    event("content_block_start", index=0, content_block={
                        "type": "tool_use", "id": f"toolu_{number}", "name": call[0], "input": {}})
                    event("content_block_delta", index=0, delta={"type": "input_json_delta", "partial_json": json.dumps(call[1])})
                    event("content_block_stop", index=0)
                event("message_delta", delta={"stop_reason": stop}, usage={"output_tokens": 500})
                event("message_stop")
                self.close_connection = True

        class Quiet(ThreadingHTTPServer):
            def handle_error(self, *args):  # a stopped container hangs up in the middle
                pass

        self.http = Quiet(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self):
        self.http.shutdown()
        self.http.server_close()
