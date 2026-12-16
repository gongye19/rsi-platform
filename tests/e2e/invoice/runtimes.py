"""Run OpenCode against the deterministic invoice provider."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path

from rsi_platform.receiver import canonical, digest, opencode_uses_v1_config

from .http_fixture import InvoiceModel, read_object, send, text_parts
from .scenario import SKILL_NAME

OPENCODE_MODEL = "invoice-fixture/invoice"
CALL_ID = "call_invoice_skill_fixture"


def skill_result(messages: list) -> str:
    for message in reversed(messages):
        if message["role"] == "tool" and message.get("tool_call_id") == CALL_ID:
            return text_parts(message.get("content"))
        if isinstance(message.get("content"), list):
            for part in message["content"]:
                if part.get("type") == "tool_result" and part.get("tool_use_id") == CALL_ID and not part.get("is_error"):
                    return text_parts(part.get("content"))
    return ""


class NativeInvoiceModel(InvoiceModel):
    def do_POST(self):
        if not self.path.endswith(("/messages", "/chat/completions")):
            return send(self, 404, {"error": "unknown model route"})
        body = read_object(self, limit=2_000_000)
        messages = body["messages"]
        user = "\n".join(text_parts(item.get("content")) for item in messages if item["role"] == "user")
        invoice = re.search(r"(?m)^RSI_INVOICE_INPUT (\d+) (\d+) (\d+)\b", user)
        result = skill_result(messages)
        system = "\n".join([text_parts(body.get("system")),
                            *(text_parts(item.get("content")) for item in messages
                              if item["role"] in {"system", "developer"})])
        schemas = {tool.get("function", tool)["name"]: tool.get("function", tool)
                   for tool in body.get("tools", [])}
        skill = schemas.get("skill", {})
        arguments = skill.get("parameters", skill.get("input_schema", {})).get("properties", {})
        visible = bool(result)
        call = {"digest": digest(body), "path": self.path, "invoice_request": invoice is not None, "system_text": system,
                "tools": list(schemas), "skill_arguments": list(arguments),
                "tool_result": result,
                "tool_call_id": CALL_ID if visible else None, "fixture_usage": {"input_tokens": 12, "output_tokens": 4}}
        self.server.calls.append(call)
        if invoice is not None and not visible and skill and self.server.expected_argument is not None:
            key = self.server.expected_argument
            if key not in arguments:
                return send(self, 400, {"error": "Skill tool schema did not match the pinned runtime"})
            return self.request_skill(body["model"], {key: self.server.skill_name})
        answer = "Invoice total"
        instructions = system if self.server.expected_argument is None else system + "\n" + result
        if invoice is not None and instructions:
            quantity, price, adjustment = map(int, invoice.groups())
            net = quantity * price - (adjustment if "subtract adjustment_cents" in instructions else 0)
            answer = f"USD {net // 100}.{net % 100:02d}"
        if self.path.endswith("/messages"):
            self.messages(body["model"], answer)
        else:
            self.chat(body["model"], answer)

    def request_skill(self, model: str, arguments: dict):
        if self.path.endswith("/messages"):
            events = [
                {"type": "message_start", "message": {"id": "msg_skill_invoice", "type": "message",
                 "role": "assistant", "model": model, "content": [], "stop_reason": None,
                 "stop_sequence": None, "usage": {"input_tokens": 12, "output_tokens": 0}}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": CALL_ID,
                 "name": "skill", "input": {}}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta",
                 "partial_json": json.dumps(arguments)}},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                 "usage": {"output_tokens": 4}},
                {"type": "message_stop"},
            ]
            return self.stream((item["type"], item) for item in events)
        call = {"index": 0, "id": CALL_ID, "type": "function",
                "function": {"name": "skill", "arguments": json.dumps(arguments)}}
        def chunk(delta, finish=None):
            return {"id": "demo-invoice-skill", "object": "chat.completion.chunk", "created": 1, "model": model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        self.stream([(None, chunk({"role": "assistant", "tool_calls": [call]})),
                     (None, chunk({}, "tool_calls")), (None, b"[DONE]")])


@contextmanager
def provider(expected_argument: str | None, skill_name: str = SKILL_NAME):
    with ThreadingHTTPServer(("127.0.0.1", 0), NativeInvoiceModel) as server:
        server.calls = []
        server.expected_argument = expected_argument
        server.skill_name = skill_name
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def run_native(command: list[str], workspace: Path, version: str, source: Path, text: str, task: dict, *,
               modules: Path | None, agent_name: str | None = None, skill_name: str | None = None,
               instruction_files: tuple[Path, ...] = ()):
    home = workspace / "home"
    home.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "NO_PROXY": "127.0.0.1,localhost"}
    numbers = " ".join(str(task[key]) for key in ("quantity", "unit_price_cents", "adjustment_cents"))
    legacy = opencode_uses_v1_config(version)
    skill_argument = None
    skill_instruction = ""
    if skill_name is not None:
        skill_argument = "name" if legacy else "id"
        skill_instruction = f"Load the {skill_name} skill first. "
    task_text = f"{task['question']}\n{skill_instruction}Return USD n.nn.\nRSI_INVOICE_INPUT {numbers}"
    activation = {}
    with provider(skill_argument, skill_name or SKILL_NAME) as upstream:
        base_url = f"http://127.0.0.1:{upstream.server_port}/v1"
        sandbox = Path("/usr/bin/sandbox-exec")
        if sandbox.is_file():
            # The OpenCode 2 standalone CLI also connects to its own local server.
            port = str(upstream.server_port) if legacy else "*"
            sbpl = ('(version 1) (allow default) (deny network-outbound) '
                    f'(allow network-outbound (remote tcp "localhost:{port}"))')
            command = [str(sandbox), "-p", sbpl, *command]
        try:
            session, answer = run_opencode(command, env, workspace, source, task_text, base_url, legacy=legacy,
                                           modules=modules, instruction_files=instruction_files,
                                           agent_name=agent_name, skill=skill_name is not None)
            if agent_name is not None:
                agent = observed_agent(workspace, session, legacy=legacy)
                if agent != agent_name:
                    raise RuntimeError("OpenCode reported a different Agent for the invoice session")
                activation["observed_agent"] = agent
        finally:
            calls = upstream.calls.copy()
            (workspace / "model-calls.json").write_bytes(canonical(calls))
    if skill_name is not None:
        matches = [call for call in calls if call["tool_call_id"] == CALL_ID and text.strip() in call["tool_result"]
                   and str(source.parent) in call["tool_result"]]
    else:
        matches = [call for call in calls if call["invoice_request"] and text.strip() in call["system_text"]]
    if not matches or not session:
        raise RuntimeError("The native candidate did not reach the invoice model request")
    for instruction in instruction_files:
        expected = instruction.read_text(encoding="utf-8")
        if not any(expected.strip() in call["system_text"] for call in calls):
            raise RuntimeError(f"Runtime did not include {instruction.name} in the model request")
    return session, answer.strip(), calls, matches[0], activation


def observed_agent(workspace: Path, session: str, *, legacy: bool) -> str:
    database = workspace / "data/opencode/opencode.db"
    query = ("SELECT data FROM message WHERE session_id = ?" if legacy else
             "SELECT data FROM session_message WHERE session_id = ? AND type = 'assistant'")
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        messages = [json.loads(row[0]) for row in connection.execute(query, (session,))]
    agents = {message.get("agent") for message in messages if not legacy or message.get("role") == "assistant"}
    if len(agents) != 1 or None in agents:
        raise RuntimeError("OpenCode session does not identify one assistant Agent")
    return agents.pop()


def run_opencode(command, env, workspace, source, prompt, base_url, *, legacy, modules,
                 instruction_files, agent_name, skill):
    config = {"model": OPENCODE_MODEL, "compaction": {"auto": False}}
    model = {"name": "Invoice fixture", "limit": {"context": 32000, "output": 1024}}
    auth = {"baseURL": base_url, "apiKey": "local-invoice-fixture"}
    if legacy:
        config.update({"small_model": config["model"],
                       "enabled_providers": ["invoice-fixture"],
                       "permission": {"*": "deny", **({"skill": "allow"} if skill else {})},
                       "provider": {"invoice-fixture": {"npm": "@ai-sdk/openai-compatible", "options": auth,
                                                        "models": {"invoice": model}}}})
    else:
        permissions = [{"action": "*", "resource": "*", "effect": "deny"}]
        if skill:
            permissions.append({"action": "skill", "resource": "*", "effect": "allow"})
        config.update({"automations": False, "permissions": permissions,
                       "providers": {"invoice-fixture": {"package": "@ai-sdk/openai-compatible", "settings": auth,
                                                         "models": {"invoice": model}}}})
    if skill:
        roots = [str(source.parents[1])]
        config["skills"] = {"paths": roots} if legacy else roots
    if instruction_files:
        config["instructions"] = [str(path) for path in instruction_files]
    for key, name in (("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data"), ("XDG_CACHE_HOME", "cache"),
                      ("XDG_STATE_HOME", "state"), ("TMPDIR", "tmp")):
        path = workspace / name
        path.mkdir()
        env[key] = str(path)
    config_path = workspace / "opencode.json"
    if agent_name is not None:
        # Keep the fixed provider config in global config, and let the CLI read
        # the candidate's native agent-only file by its actual checkout path.
        global_config = Path(env["XDG_CONFIG_HOME"]) / "opencode"
        global_config.mkdir()
        (global_config / "opencode.json").write_bytes(canonical(config))
        config_path = source
    else:
        config_path.write_bytes(canonical(config))
    if modules is not None:
        (workspace / "node_modules").symlink_to(modules, target_is_directory=True)
    env.update({"OPENCODE_CONFIG": str(config_path), "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
                "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1"})
    flags = [] if legacy else ["--standalone"]
    if agent_name is not None:
        flags.extend(("--agent", agent_name))
    result = subprocess.run([*command, "run", *flags, "--format", "json", "--", prompt], cwd=workspace, env=env,
                            capture_output=True, text=True, timeout=35)
    (workspace / "turn.stderr").write_text(result.stderr, encoding="utf-8")
    (workspace / "turn.stdout").write_text(result.stdout, encoding="utf-8")
    if result.returncode != 0:
        raise RuntimeError(f"OpenCode exited with {result.returncode}")
    events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    sessions = {event.get("sessionID") or event.get("sessionId") for event in events}
    sessions.discard(None)
    if len(sessions) != 1 or any(event.get("type") == "error" for event in events):
        raise RuntimeError("OpenCode did not complete one native session")
    answer = "".join(event.get("part", {}).get("text", "") for event in events if event.get("type") == "text")
    return sessions.pop(), answer
