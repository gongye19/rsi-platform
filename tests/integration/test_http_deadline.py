"""Exercise response deadlines against a real loopback socket."""
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from rsi_platform.infrastructure.http import HttpFailure, JsonHttp, request_with_retry
from rsi_platform.protocols.model import InfrastructureError
from rsi_platform.receiver.model_gateway import serving


class DeadlineTest(unittest.TestCase):
    def setUp(self):
        self.requests = []
        seen = self.requests

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                seen.append(self.headers.get("Idempotency-Key"))
                if self.path == "/retry" and len(seen) == 1:
                    self.send_error(503)
                    return
                self.send_response(200)
                payload = b"x" * 200000 if self.path == "/large" else b'{"result":true}'
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if self.path == "/truncated":
                    self.wfile.write(payload[:-1])
                elif self.path == "/large":
                    self.wfile.write(payload)
                else:
                    for byte in payload:
                        try:
                            self.wfile.write(bytes([byte]))
                        except OSError:
                            return
                        time.sleep(0.05)

        server = self.enterContext(serving(ThreadingHTTPServer(("127.0.0.1", 0), Handler)))
        self.client = JsonHttp(f"http://127.0.0.1:{server.server_port}")

    def test_drip_response_cannot_extend_a_shared_retry_deadline(self):
        started = time.monotonic()
        with self.assertRaisesRegex(InfrastructureError, "Deadline expired"):
            request_with_retry(self.client, "/retry", deadline=started + 0.2, idempotency_key="same",
                               pause=lambda *_: time.sleep(0.05))
        self.assertLess(time.monotonic() - started, 0.6)
        self.assertEqual(self.requests, ["same", "same"])

    def test_large_response_size_limit_and_truncation(self):
        def read(path, limit):
            return self.client.read(path, body=None, deadline=time.monotonic() + 2,
                                    limit=limit, accept="application/octet-stream")
        self.assertEqual(len(read("/large", 200000)), 200000)
        with self.assertRaisesRegex(InfrastructureError, "exceeds"):
            read("/large", 199999)
        with self.assertRaises(HttpFailure):
            read("/truncated", 100)
