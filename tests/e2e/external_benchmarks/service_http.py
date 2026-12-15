"""Small HTTP helpers shared by the two reference benchmark services."""

import hmac
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DATASET_VERSION = "v2"


class RequestError(Exception):
    def __init__(self, status, code, message):
        self.status = status
        self.problem = {"code": code, "message": message, "retryable": status in {429, 503}}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, status, value, *, content_type="application/json"):
        data = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def payload(self):
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= 32_000_000:
            raise RequestError(422, "invalid_length", "A bounded JSON request body is required")
        body = json.loads(self.rfile.read(length))
        if not isinstance(body, dict):
            raise ValueError("A JSON object is required")
        return body

    def scope(self):
        token = self.headers.get("Authorization", "")
        for scope, secret in self.server.app.tokens.items():
            if hmac.compare_digest(token.encode(), ("Bearer " + secret).encode()):
                return scope
        raise RequestError(401, "unauthorized", "A scoped service credential is required")

    def dispatch(self):
        try:
            self.server.app.handle(self, self.scope())
        except RequestError as exc:
            self.reply(exc.status, exc.problem)
        except (ValueError, KeyError, TypeError) as exc:
            self.reply(422, {"code": "invalid_request", "message": str(exc)[:1000], "retryable": False})

    do_GET = dispatch
    do_POST = dispatch


def serve(app):
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.app = app
        print(f"http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()
