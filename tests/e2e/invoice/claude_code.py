"""Native Claude Code print-mode invoice probe with a loopback Anthropic fixture."""

import json
import os
import re
import subprocess
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from rsi_platform.protocols.model import digest

SKILL = "project/.claude/skills/invoice-check/SKILL.md"
RULES = "project/CLAUDE.md"
PROMPT = "project/.claude/rsi-system-prompt.md"
_SUPPORTED = {SKILL, RULES, PROMPT}


def text(content):
    if isinstance(content, str):
        return content
    return "\n".join(block["text"] for block in content or [] if block.get("type") == "text")


class AnthropicFixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def json(self, status, value):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.json(404, {"type": "error", "error": {"type": "not_found_error", "message": "Fixture endpoint"}})

    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0))
        if size > 2_000_000:
            return self.json(413, {})
        body = json.loads(self.rfile.read(size) or b"{}")
        path = urlsplit(self.path).path
        if path == "/v1/messages/count_tokens":
            return self.json(200, {"input_tokens": 64})
        if path != "/v1/messages":
            return self.do_GET()
        system = text(body.get("system"))
        users = "\n".join(text(row["content"]) for row in body.get("messages", []) if row["role"] == "user")
        tools = [item["name"] for item in body.get("tools", [])]
        call = {"digest": digest(body), "system": system, "user_context": users, "tools": tools}
        self.server.calls.append(call)
        skills = self.server.skill is not None
        need_skill = skills and len(self.server.calls) == 1 and "Skill" in tools
        invoice = re.search(r"(?m)^RSI_INVOICE_INPUT (\d+) (\d+) (\d+)\b", users)
        answer = "Invoice input unavailable"
        if invoice:
            quantity, price, adjustment = map(int, invoice.groups())
            total = quantity * price
            instructions = system + "\n" + users
            if "[project rules]" in users:
                instructions = users
            elif "[system prompt]" in users:
                instructions = system
            if "subtract adjustment_cents" in instructions:
                total -= adjustment
            answer = f"USD {total // 100}.{total % 100:02d}"
        content = ({"type": "tool_use", "name": "Skill", "id": "toolu_invoice_skill", "input": {"skill": "invoice-check"}}
                   if need_skill else {"type": "text", "text": answer})
        reason = "tool_use" if need_skill else "end_turn"
        usage = {"input_tokens": 70, "output_tokens": 12, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        message = {"id": f"msg_fixture_{len(self.server.calls)}", "type": "message", "role": "assistant",
                   "model": body["model"], "content": [content], "usage": usage,
                   "stop_reason": reason, "stop_sequence": None}
        if not body.get("stream"):
            return self.json(200, message)
        start = {**message, "content": [], "stop_reason": None, "usage": {**usage, "output_tokens": 0}}
        block = {**content, "input": {}} if need_skill else {"type": "text", "text": ""}
        delta = ({"type": "input_json_delta", "partial_json": json.dumps(content["input"])}
                 if need_skill else {"type": "text_delta", "text": content["text"]})
        events = [
            {"type": "message_start", "message": start},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": None}, "usage": {"output_tokens": 12}},
            {"type": "message_stop"},
        ]
        data = "".join(f"event: {item['type']}\ndata: {json.dumps(item)}\n\n" for item in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@contextmanager
def provider(skill):
    with ThreadingHTTPServer(("127.0.0.1", 0), AnthropicFixture) as server:
        server.skill = skill
        server.calls = []
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def run_claude(binary: Path, workspace: Path, native: Path, files: dict, task: dict):
    if files.keys() - _SUPPORTED:
        raise ValueError("The Claude Code invoice service supports CLAUDE.md, the append prompt and invoice-check Skill")
    sandbox = Path("/usr/bin/sandbox-exec")
    if not sandbox.is_file():
        raise RuntimeError("The Claude invoice probe requires a local outbound-network sandbox on macOS")
    project, home = native / "project", workspace / "claude-home"
    project.mkdir(exist_ok=True)
    home.mkdir()
    mcp = workspace / "empty-mcp.json"
    mcp.write_text('{"mcpServers":{}}', encoding="utf-8")
    skill = files.get(SKILL)
    numbers = " ".join(str(task[key]) for key in ("quantity", "unit_price_cents", "adjustment_cents"))
    prompt = f"{task['question']}\nReturn USD n.nn.\nRSI_INVOICE_INPUT {numbers}"
    if skill:
        prompt = "Activate the invoice-check Skill before answering.\n" + prompt
    with provider(skill) as endpoint:
        port = endpoint.server_port
        profile = (f'(version 1) (allow default) (deny network-outbound) '
                   f'(allow network-outbound (remote tcp "localhost:{port}")) '
                   f'(deny file-write*) (allow file-write* (subpath {json.dumps(str(workspace.resolve()))}) '
                   f'(literal "/dev/null"))')
        env = {
            "PATH": os.environ["PATH"], "HOME": str(home), "CLAUDE_CONFIG_DIR": str(home), "TMPDIR": str(home),
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}", "ANTHROPIC_API_KEY": "local-rsi-fixture",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
            "DISABLE_AUTOUPDATER": "1", "DISABLE_TELEMETRY": "1",
        }
        command = [str(sandbox), "-p", profile, str(binary), "-p", prompt, "--verbose", "--output-format", "stream-json",
                   "--setting-sources", "project", "--strict-mcp-config", "--mcp-config", str(mcp),
                   "--model", "claude-sonnet-4-6", "--effort", "low", "--no-session-persistence",
                   "--max-turns", "3", "--tools", "Skill" if skill else ""]
        if PROMPT in files:
            command.extend(("--append-system-prompt-file", str(native / PROMPT)))
        result = subprocess.run(command, env=env, cwd=project, capture_output=True, timeout=45, check=False)
        (workspace / "claude.stderr.log").write_bytes(result.stderr)
        (workspace / "claude.stdout.jsonl").write_bytes(result.stdout)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        final = next((event for event in reversed(events) if event.get("type") == "result"), {})
        if result.returncode or final.get("is_error") or not final.get("session_id") or not isinstance(final.get("result"), str):
            raise ValueError(f"Claude Code did not complete its native session: {final.get('subtype', result.returncode)}")
        calls = endpoint.calls
    visible = {}
    for path, column in ((RULES, "user_context"), (PROMPT, "system"), (SKILL, "user_context")):
        if path not in files:
            continue
        expected = files[path]
        if path == SKILL:
            expected = expected.split("\n---\n", 1)[1]
            witnessed = any('toolu_invoice_skill' in json.dumps(event) and '"name": "Skill"' in json.dumps(event)
                            for event in events if event.get("type") == "assistant")
            if not witnessed:
                raise ValueError("The native session did not invoke the invoice Skill")
        call = next((row for row in reversed(calls) if expected.strip() and expected.strip() in row[column]), None)
        if call is None:
            raise ValueError(f"Claude Code did not make {path} visible to the fixture model")
        visible[path] = call["digest"]
    usage = final.get("usage", {})
    return final["session_id"], final["result"], calls, visible, {
        "input_tokens": usage.get("input_tokens", 0), "output_tokens": usage.get("output_tokens", 0),
        "total_tokens": usage.get("input_tokens", 0) + usage.get("output_tokens", 0),
    }
