"""Fixture HTTP response helpers and DSH headless config inspection."""
from __future__ import annotations

import json
import subprocess
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import yaml
from rsi_platform.protocols.model import canonical


def send(handler, code: int, obj) -> None:
    data = canonical(obj)
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def read_object(handler, limit: int = 128_000) -> dict:
    size = int(handler.headers.get("Content-Length", "0"))
    if not 0 < size <= limit:
        raise ValueError("invalid body size")
    value = json.loads(handler.rfile.read(size))
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def text_parts(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(row["text"] for row in value if isinstance(row, dict)
                         and row.get("type") == "text" and isinstance(row.get("text"), str))
    return ""


class InvoiceModel(BaseHTTPRequestHandler):
    """SSE response formats used by the native runtime fixture."""

    def log_message(self, *_args):
        pass

    def stream(self, events) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event, body in events:
            if event:
                self.wfile.write(f"event: {event}\n".encode())
            data = body if isinstance(body, bytes) else canonical(body)
            self.wfile.write(b"data: " + data + b"\n\n")

    def messages(self, model: str, answer: str) -> None:
        items = [
            {"type": "message_start", "message": {"id": "invoice-msg", "type": "message", "role": "assistant",
             "model": model, "content": [], "stop_reason": None, "stop_sequence": None,
             "usage": {"input_tokens": 12, "output_tokens": 0}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": answer}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
             "usage": {"output_tokens": 4}},
            {"type": "message_stop"},
        ]
        self.stream((item["type"], item) for item in items)

    def chat(self, model: str, answer: str) -> None:
        def chunk(delta, finish=None):
            return {"id": "invoice-chat", "object": "chat.completion.chunk", "created": 1, "model": model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        self.stream([(None, chunk({"role": "assistant", "content": answer})),
                     (None, chunk({}, "stop")), (None, b"[DONE]")])


def launch(command: list[str], workspace: Path, name: str, env: dict, *, prompt: str | None = None) -> str:
    result = subprocess.run(command, cwd=workspace, env=env, input=prompt, capture_output=True, text=True, timeout=35)
    (workspace / f"{name}.stderr").write_text(result.stderr, encoding="utf-8")
    (workspace / f"{name}.stdout").write_text(result.stdout, encoding="utf-8")
    if result.returncode != 0:
        raise RuntimeError(f"DSH {name} exited with {result.returncode}")
    return result.stdout


def effective_row(output: str, row_id: str) -> dict:
    # DSH may emit lazy !!js tags elsewhere; load only the selected row's config.
    def find(value):
        if isinstance(value, yaml.MappingNode):
            entries = {key.value: child for key, child in value.value if isinstance(key, yaml.ScalarNode)}
            if getattr(entries.get("id"), "value", None) == row_id and "config" in entries:
                yield {"id": row_id, "config": yaml.safe_load(yaml.serialize(entries["config"]))}
            for child in entries.values():
                yield from find(child)
        elif isinstance(value, yaml.SequenceNode):
            for child in value.value:
                yield from find(child)

    rows = list(find(yaml.compose(output)))
    if len(rows) != 1:
        raise RuntimeError("Did not find exactly one target row in DSH effective configuration")
    return rows[0]
