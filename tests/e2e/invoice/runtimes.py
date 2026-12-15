"""Native invoice demo runtimes. The local provider can only see model requests."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path

from rsi_platform.integrations.harnesses.registry import (
    AGENT_PROMPT_PROTOCOL,
    RULES_PROTOCOL,
    SKILL_PROTOCOL,
    opencode_uses_v1_config,
)
from rsi_platform.protocols.model import canonical, digest

from invoice.dsh import (
    InvoiceModel,
    effective_row,
    launch,
    read_object,
    send,
    text_parts,
)

SKILL_NAME = "invoice-check"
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
                "tool_call_id": CALL_ID if visible else None}
        if hook := self.headers.get("x-rsi-invoice-hook"):
            call["invoice_hook"] = hook
        if self.server.capture_skill_metadata and skill:
            call["skill_metadata"] = {"description": skill.get("description"), "parameters": arguments}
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
def provider(expected_argument: str | None, skill_name: str = SKILL_NAME, *, capture_skill_metadata: bool = False):
    with ThreadingHTTPServer(("127.0.0.1", 0), NativeInvoiceModel) as server:
        server.calls = []
        server.expected_argument = expected_argument
        server.skill_name = skill_name
        server.capture_skill_metadata = capture_skill_metadata
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def run_native(command: list[str], workspace: Path, adapter, source: Path, text: str, task: dict, *,
               modules: Path | None, skill_name: str = SKILL_NAME, instruction_files: tuple[Path, ...] = (),
               plugin_files: tuple[Path, ...] = (), tool_metadata: Path | None = None):
    home = workspace / "home"
    home.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "NO_PROXY": "127.0.0.1,localhost"}
    if tool_metadata is not None:
        env["RSI_TOOL_METADATA"] = str(tool_metadata)
        if opencode_uses_v1_config(adapter.binding.runtime_version):
            env["RSI_OPENCODE_LEGACY"] = "1"
    numbers = " ".join(str(task[key]) for key in ("quantity", "unit_price_cents", "adjustment_cents"))
    skill = adapter.binding.protocol == SKILL_PROTOCOL
    skill_instruction = f"Load the {skill_name} skill first. " if skill else ""
    task_text = f"{task['question']}\n{skill_instruction}Return USD n.nn.\nRSI_INVOICE_INPUT {numbers}"
    activation = {}
    with provider(adapter.component.tool_argument, skill_name, capture_skill_metadata=tool_metadata is not None) as upstream:
        base_url = f"http://127.0.0.1:{upstream.server_port}/v1"
        sandbox = Path("/usr/bin/sandbox-exec")
        if sandbox.is_file():
            # The OpenCode 2 standalone CLI also connects to its own local server.
            standalone = (adapter.binding.family == "opencode"
                          and not opencode_uses_v1_config(adapter.binding.runtime_version))
            port = "*" if standalone else str(upstream.server_port)
            sbpl = ('(version 1) (allow default) (deny network-outbound) '
                    f'(allow network-outbound (remote tcp "localhost:{port}"))')
            command = [str(sandbox), "-p", sbpl, *command]
        try:
            if adapter.binding.family == "dsh":
                session, answer, events, effective = run_dsh(command, env, workspace, source, task_text, base_url,
                                                              skill=skill, extra_patches=instruction_files)
                if effective is not None:
                    activation["effective_row"] = effective
            else:
                session, answer, events = run_opencode(command, env, workspace, source, task_text, base_url,
                                                       adapter, modules, instruction_files, plugin_files)
                if adapter.binding.protocol == AGENT_PROMPT_PROTOCOL:
                    agent = observed_agent(workspace, session, adapter.binding.runtime_version)
                    if agent != adapter.agent:
                        raise RuntimeError("OpenCode reported a different Agent for the invoice session")
                    activation["observed_agent"] = agent
        finally:
            calls = upstream.calls.copy()
            (workspace / "model-calls.json").write_bytes(canonical(calls))
    if skill:
        matches = [call for call in calls if call["tool_call_id"] == CALL_ID and text.strip() in call["tool_result"]
                   and str(source.parent) in call["tool_result"]]
    else:
        matches = [call for call in calls if call["invoice_request"] and text.strip() in call["system_text"]]
    if not matches or not session:
        raise RuntimeError("The native candidate did not reach the invoice model request")
    for instruction in instruction_files:
        expected = instruction.read_text(encoding="utf-8")
        if adapter.binding.family == "dsh":
            expected = json.loads(expected)[0]["config"]["personaPrefix"]
        if not any(expected.strip() in call["system_text"] for call in calls):
            raise RuntimeError(f"Runtime did not include {instruction.name} in the model request")
    return session, answer.strip(), events, calls, matches[0], activation


def observed_agent(workspace: Path, session: str, version: str) -> str:
    database = workspace / "data/opencode/opencode.db"
    legacy = opencode_uses_v1_config(version)
    query = ("SELECT data FROM message WHERE session_id = ?" if legacy else
             "SELECT data FROM session_message WHERE session_id = ? AND type = 'assistant'")
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        messages = [json.loads(row[0]) for row in connection.execute(query, (session,))]
    agents = {message.get("agent") for message in messages if not legacy or message.get("role") == "assistant"}
    if len(agents) != 1 or None in agents:
        raise RuntimeError("OpenCode session does not identify one assistant Agent")
    return agents.pop()


def run_dsh(command, env, workspace, source, prompt, base_url, *, skill, extra_patches):
    env.update({"DSH_HOME": str(workspace / "home/.dsh"), "DEEPSEEK_API_KEY": "local-invoice-fixture",
                "DEEPSEEK_BASE_URL": base_url, "DSH_TELEMETRY_MODE": "DISABLED", "DSH_PERMISSION_MODE": "read-only",
                "DSH_NO_UPDATE_NOTIFIER": "1"})
    patch = workspace / "business.patch.yml"
    rows = [{"id": "session-log-deepseek", "disabled": True}]
    if skill:
        rows.append({"id": "skill-filesystem",
                     "config": {"includeDefaultRoots": False, "customSkillDirs": [str(source.parents[1])]}})
    patch.write_bytes(canonical(rows))
    prefix = [*command, "--profile", "headless", "--patch", str(patch)]
    for overlay in extra_patches:
        prefix.extend(("--patch", str(overlay)))
    effective = None
    if not skill:
        prefix.extend(("--patch", str(source)))
        effective = effective_row(launch([*prefix, "--dump-config"], workspace, "effective", env), "system-prompt")
        if effective != json.loads(source.read_bytes())[0]:
            raise RuntimeError("DSH did not apply the complete authored Persona row")
    output = launch([*prefix, "--json", "--approval-policy", "ask", "-"], workspace, "turn", env, prompt=prompt)
    events = [json.loads(line) for line in output.splitlines() if line.strip()]
    final, = (event for event in events if event.get("type") == "final")
    return final.get("sessionId"), final["text"], events, effective


def run_opencode(command, env, workspace, source, prompt, base_url, adapter, modules, instruction_files, plugin_files):
    legacy = opencode_uses_v1_config(adapter.binding.runtime_version)
    protocol = adapter.binding.protocol
    skill = protocol == SKILL_PROTOCOL
    config = {"model": "invoice-fixture/invoice", "compaction": {"auto": False}}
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
    if protocol == RULES_PROTOCOL:
        instruction_files = (*instruction_files, source)
    if instruction_files:
        config["instructions"] = [str(path) for path in instruction_files]
    if plugin_files:
        config["plugin" if legacy else "plugins"] = [path.as_uri() if legacy else str(path) for path in plugin_files]
    for key, name in (("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data"), ("XDG_CACHE_HOME", "cache"),
                      ("XDG_STATE_HOME", "state"), ("TMPDIR", "tmp")):
        path = workspace / name
        path.mkdir()
        env[key] = str(path)
    config_path = workspace / "opencode.json"
    if protocol == AGENT_PROMPT_PROTOCOL:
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
    if legacy and plugin_files and modules is not None:
        isolated_config = workspace / "legacy-config"
        global_config = Path(env["XDG_CONFIG_HOME"]) / "opencode"
        dependencies = {"@opencode-ai/plugin": adapter.binding.runtime_version}
        for directory in (workspace, isolated_config, global_config):
            if directory != workspace:
                directory.mkdir(exist_ok=True)
                (directory / "node_modules").symlink_to(modules, target_is_directory=True)
            (directory / "package.json").write_bytes(canonical({"private": True, "type": "module", "dependencies": dependencies}))
            (directory / "package-lock.json").write_bytes(canonical({"lockfileVersion": 3,
                                                                      "packages": {"": {"dependencies": dependencies}}}))
        env.update({"OPENCODE_CONFIG_DIR": str(isolated_config), "OPENCODE_DISABLE_PROJECT_CONFIG": "1"})
    env.update({"OPENCODE_CONFIG": str(config_path), "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
                "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1"})
    flags = [] if legacy else ["--standalone"]
    if protocol == AGENT_PROMPT_PROTOCOL:
        flags.extend(("--agent", adapter.agent))
    output = launch([*command, "run", *flags, "--format", "json", "--", prompt], workspace, "turn", env)
    events = [json.loads(line) for line in output.splitlines() if line.strip()]
    sessions = {event.get("sessionID") or event.get("sessionId") for event in events}
    sessions.discard(None)
    if len(sessions) != 1 or any(event.get("type") == "error" for event in events):
        raise RuntimeError("OpenCode did not complete one native session")
    answer = "".join(event.get("part", {}).get("text", "") for event in events if event.get("type") == "text")
    return sessions.pop(), answer, events
