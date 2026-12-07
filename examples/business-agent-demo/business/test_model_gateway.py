"""Local HTTP checks for the business gateway. No provider credentials needed."""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from model_gateway import MODEL_PATH, ModelGateway, serving

TOKEN = "example-upstream-token-not-a-secret"
LOCAL_TOKEN = "fresh-loopback-gateway-token"
USAGE = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
FIRST_EVENT = b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
END = b'data: ' + json.dumps({"choices": [{"finish_reason": "stop"}], "usage": USAGE}).encode() + b'\n\ndata: [DONE]\n\n'


class Stub(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.seen.append((body, self.path, self.headers.get("Authorization")))
        mode = json.loads(body)["model"]
        if mode in {"stream", "partial"}:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(FIRST_EVENT)
            self.wfile.flush()
            if mode == "stream" and self.server.unblock.wait(timeout=2):
                self.wfile.write(END)
            return
        status = 429 if mode == "limited" else 200
        payload = {"error": {"code": "rate_limit"}} if status == 429 else {"choices": [], "usage": USAGE}
        content = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_):
        pass


class GatewayTest(unittest.TestCase):
    def exchange(self, mode):
        request = {"model": mode, "messages": [{"role": "user", "content": "public task"}]}
        encoded = json.dumps(request).encode()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.jsonl"
            with serving(ThreadingHTTPServer(("127.0.0.1", 0), Stub)) as upstream:
                upstream.seen, upstream.unblock = [], threading.Event()
                with serving(ModelGateway(
                    base_url=f"http://127.0.0.1:{upstream.server_port}/v1", key=TOKEN, local_token=LOCAL_TOKEN,
                    timeout=3, path=path, request_id="request-1", provider="test",
                )) as proxy:
                    url = f"http://127.0.0.1:{proxy.server_port}{MODEL_PATH}"
                    with self.assertRaises(urllib.error.HTTPError) as refused:
                        urllib.request.urlopen(urllib.request.Request(url, encoded), timeout=4)
                    with refused.exception as error:
                        self.assertEqual(error.code, 401)
                    self.assertFalse(path.exists())
                    self.assertEqual(upstream.seen, [])
                    target = urllib.request.Request(url, encoded,
                        {"Content-Type": "application/json", "x-business-session-id": "ses_test",
                         "Authorization": f"Bearer {LOCAL_TOKEN}"})
                    try:
                        response = urllib.request.urlopen(target, timeout=4)
                    except urllib.error.HTTPError as error:
                        response = error
                    with response:
                        if mode == "stream":
                            self.assertEqual(FIRST_EVENT, response.read(len(FIRST_EVENT)))
                            self.assertFalse(path.exists())
                            upstream.unblock.set()
                        content = response.read()
                        status = response.status
                self.assertEqual(upstream.seen, [(encoded, MODEL_PATH, f"Bearer {TOKEN}")])
            logged = path.read_text()
            self.assertNotIn(TOKEN, logged)
            self.assertNotIn(LOCAL_TOKEN, logged)
            self.assertEqual(len(logged.splitlines()), 1)
            entry = json.loads(logged)
            self.assertEqual(entry["request"], request)
            self.assertEqual(entry["request_id"], "request-1")
            self.assertEqual(entry["session_id"], "ses_test")
            return status, content, entry

    def test_streaming_and_usage(self):
        status, content, entry = self.exchange("stream")
        self.assertEqual((status, content), (200, END))
        self.assertTrue(entry["complete"])
        self.assertEqual(entry["usage"], USAGE)
        self.assertEqual(len(entry["response"]), 2)

    def test_buffered_json(self):
        status, content, entry = self.exchange("buffered")
        self.assertEqual(status, 200)
        self.assertTrue(entry["complete"])
        self.assertEqual(entry["response"], json.loads(content))
        self.assertEqual(entry["usage"], USAGE)

    def test_upstream_error(self):
        status, content, entry = self.exchange("limited")
        self.assertEqual(status, 429)
        self.assertFalse(entry["complete"])
        self.assertEqual(entry["failure_kind"], "upstream_http_error")
        self.assertEqual(entry["response"], json.loads(content))

    def test_incomplete_stream_is_retained(self):
        status, content, entry = self.exchange("partial")
        self.assertEqual((status, content), (200, FIRST_EVENT))
        self.assertFalse(entry["complete"])
        self.assertEqual(entry["failure_kind"], "upstream_stream_incomplete")
        self.assertEqual(len(entry["response"]), 1)


if __name__ == "__main__":
    unittest.main()
