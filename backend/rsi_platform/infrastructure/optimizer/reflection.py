"""Budgeted reflection model access for original optimizer adapters."""
from __future__ import annotations

import json
import time
from pathlib import Path

from rsi_platform.infrastructure.http import connection
from rsi_platform.infrastructure.progress import progress
from rsi_platform.protocols.model import InfrastructureError, digest
from rsi_platform.protocols.validation import positive, required_text


class ReflectionModel:
    def __init__(self, settings: dict, max_calls: int):
        mode = required_text(settings, "mode")
        self.identity: dict
        self.calls = 0
        self.max_calls = max_calls
        self.fixture = None
        self.script = None
        if mode == "fixture":
            self.fixture = Path(required_text(settings, "proposal_file")).read_text(encoding="utf-8")
            self.identity = {"mode": mode, "response_digest": digest(self.fixture)}
        elif mode == "chat-fixture":
            self.script = json.loads(Path(required_text(settings, "proposal_file")).read_text(encoding="utf-8"))
            if not isinstance(self.script, list) or not self.script or any(
                not isinstance(row, dict) or not isinstance(row.get("contains"), str)
                or not row["contains"] or not isinstance(row.get("message"), dict) for row in self.script
            ):
                raise ValueError("Chat fixture requires a list of contains/message objects")
            self.identity = {"mode": mode, "response_digest": digest(self.script)}
        elif mode == "chat-completions":
            self.model = required_text(settings, "model")
            self.timeout = positive(settings.get("timeout_seconds", 60), "worker.timeout_seconds")
            self.http = connection(settings, socket_timeout=self.timeout)
            self.identity = {"mode": mode, "model": self.model, "endpoint_digest": digest(self.http.base_url)}
            if "model_version" in settings:
                self.identity["model_version"] = required_text(settings, "model_version")
            self.options = settings.get("model_options", {})
            if not isinstance(self.options, dict) or self.options.keys() - {
                "max_tokens", "temperature", "thinking", "reasoning_effort",
            }:
                raise ValueError("worker.model_options accepts max_tokens, temperature, thinking and reasoning_effort")
            if "max_tokens" in self.options:
                positive(self.options["max_tokens"], "worker.model_options.max_tokens", integer=True)
            if "temperature" in self.options:
                temperature = self.options["temperature"]
                if type(temperature) not in (int, float) or not 0 <= temperature <= 2:
                    raise ValueError("worker.model_options.temperature must be between 0 and 2")
            if "thinking" in self.options and self.options["thinking"] not in ({"type": "enabled"}, {"type": "disabled"}):
                raise ValueError("worker.model_options.thinking requires an enabled or disabled type")
            if "reasoning_effort" in self.options:
                required_text(self.options, "reasoning_effort")
            if self.options:
                self.identity["model_options"] = self.options
        else:
            raise ValueError("Reflection requires a chat-completions model or fixture")

    def chat(self, request: dict) -> dict:
        messages = request.get("messages")
        if not isinstance(messages, list) or not messages or not all(isinstance(row, dict) for row in messages):
            raise InfrastructureError("Invalid optimizer model messages")
        if self.calls >= self.max_calls:
            raise InfrastructureError("Optimizer model call budget exceeded")
        self.calls += 1
        progress("optimizer model call %d/%d", self.calls, self.max_calls)
        if self.fixture is not None or self.script is not None:
            message = {"content": self.fixture} if self.script is None else None
            if self.script is not None:
                text = json.dumps(messages, ensure_ascii=False)
                message = next((row["message"] for row in self.script if row["contains"] in text), None)
            if message is None:
                raise InfrastructureError("No chat fixture matched the optimizer request")
            return {"id": "rsi-fixture", "created": 0, "model": "rsi-fixture", "object": "chat.completion",
                    "choices": [{"index": 0, "message": {"role": "assistant", **message}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
        options = self.options | {key: request[key] for key in ("max_tokens", "temperature", "response_format", "tools", "tool_choice")
                                  if key in request and request[key] is not None}
        return self.http.request("/chat/completions", deadline=time.monotonic() + self.timeout,
                                 body={"model": self.model, "messages": messages, "stream": False, **options})

    def complete(self, prompt: str) -> str:
        if not isinstance(prompt, str) or not prompt:
            raise InfrastructureError("Invalid reflection prompt")
        payload = self.chat({"messages": [{"role": "user", "content": prompt}]})
        try:
            reply = payload["choices"][0]["message"]["content"]
        except (TypeError, KeyError, IndexError) as exc:
            raise InfrastructureError("Invalid reflection model response") from exc
        if not isinstance(reply, str) or not reply.strip():
            raise InfrastructureError("Reflection model returned no text")
        return reply
