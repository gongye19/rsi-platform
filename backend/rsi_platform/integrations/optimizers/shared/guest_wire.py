"""Sandbox-only transport for unmodified upstream SDKs."""

import json
import base64
import sys
import tarfile
from contextlib import contextmanager, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread

_wire = sys.stdout
_lock = Lock()


def notify(operation, **payload):
    print(json.dumps({"operation": operation, **payload}, allow_nan=False), file=_wire, flush=True)


def request(operation, **payload):
    with _lock:
        notify(operation, **payload)
        return json.loads(sys.stdin.readline())["value"]


def evaluate(candidate, case_ids, *, capture_traces=True, transient=False):
    return request("evaluate", candidate=candidate, case_ids=case_ids, capture_traces=capture_traces, transient=transient)


def export_file(config, artifact_id, path):
    if artifact_id in config.get("artifact_exports", ()):
        with path.open("rb") as stream:
            payload = stream.read(1_048_577)
        if len(payload) > 1_048_576:
            raise ValueError("Optimizer export exceeds its size limit")
        request("artifact", id=artifact_id, content_b64=base64.b64encode(payload).decode("ascii"))


def conversation(row):
    return [{"role": "user", "content": json.dumps(row["input"], ensure_ascii=False)},
            *({"role": "trace", "content": json.dumps(event, ensure_ascii=False)} for event in row["trace"]),
            {"role": "assistant", "content": row["output"]},
            {"role": "system", "content": f"Benchmark score {row['score']}: {row['reason']}"}]


def run(main):
    with redirect_stdout(sys.stderr):
        config = json.loads(sys.stdin.readline())
        with tarfile.open("/author.tar.gz") as archive:
            archive.extractall("/tmp/source", filter="data")
        source, = Path("/tmp/source").iterdir()
        sys.path.insert(0, str(source))
        notify("selected", candidate=main(config, source))


@contextmanager
def chat_endpoint():
    """Keep the author's OpenAI SDK on loopback inside the networkless guest."""
    class ChatHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            size = int(self.headers.get("Content-Length", "0"))
            if self.path != "/v1/chat/completions" or not 0 < size < 4 * 1024 * 1024:
                self.send_error(400)
                return
            try:
                body = json.loads(self.rfile.read(size))
                response = request("chat", request=body)
                data = json.dumps(response, allow_nan=False).encode()
            except (ValueError, KeyError):
                self.send_error(502)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), ChatHandler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1"
        finally:
            server.shutdown()
            thread.join()
