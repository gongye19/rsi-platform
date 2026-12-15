"""Exercise real OpenCode, the SQLite research business and original GEPA over HTTP."""
import argparse
import hashlib
import json
import os
import secrets
import sqlite3
import subprocess
import sys
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from platform_driver import PROJECT, cli, git, seed_git_demo
from rsi_platform.infrastructure.files import write_json
from rsi_platform.integrations.benchmarks.contracts import VALIDATION_BENCHMARK_FORMAT
from rsi_platform.integrations.harnesses.inventory import resource_id
from rsi_platform.protocols.trace import CANONICAL_TRACE_FORMAT
from rsi_platform.receiver import (BUNDLE_COMPONENT, BUNDLE_PROTOCOL, Binding, HarnessRepository,
                                   catalog_revision, canonical, runtime_identity)
from rsi_platform.receiver.model_gateway import serving

sys.path.insert(0, str(PROJECT / "examples" / "battery_research"))
from service import BASE, BETTER, RULE, ResearchBusiness, ResearchHTTP


class ResearchModel(BaseHTTPRequestHandler):
    """Deterministic test provider. It answers from the actual tool response."""
    def log_message(self, *_args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = request["messages"]
        result = next((row["content"] for row in reversed(messages) if row["role"] == "tool"), None)
        title_request = any(str(row.get("content", "")).startswith("Generate a title for this conversation")
                            for row in messages if row["role"] == "user")
        if title_request:
            delta, finish = {"content": "Battery literature lookup"}, "stop"
        elif result is None:
            if not any(tool["function"]["name"] == "battery_lookup" for tool in request.get("tools", [])):
                self.send_error(400, "Battery lookup tool is unavailable")
                return
            tool = {"index": 0, "id": "call_battery_lookup", "type": "function",
                    "function": {"name": "battery_lookup", "arguments": "{}"}}
            delta, finish = {"tool_calls": [tool]}, "tool_calls"
        else:
            if isinstance(result, list):
                result = "".join(part.get("text", "") for part in result)
            row = json.loads(result)
            instructions = " ".join(str(msg["content"]) for msg in messages if msg["role"] in {"system", "developer"})
            citations = [row["doi"]] if "include the DOI from the retrieved record" in instructions else []
            answer = json.dumps({"answer": row["answer"], "citations": citations}, ensure_ascii=False)
            delta = {"content": "From the literature lookup:\n```json\n" + answer + "\n```\nSource checked."}
            finish = "stop"
        def chunk(parts, reason, **extra):
            return {"id": "research-test", "model": request["model"], "object": "chat.completion.chunk",
                    "created": 1, "choices": [{"index": 0, "delta": parts, "finish_reason": reason}], **extra}
        usage = {"prompt_tokens": 110, "completion_tokens": 20, "total_tokens": 130}
        events = [chunk({"role": "assistant", **delta}, None), chunk({}, finish, usage=usage)]
        payload = b"".join(b"data: " + canonical(item) + b"\n\n" for item in events) + b"data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def write_benchmark(root, corpus, version):
    questions = [
        "锂金属电池的失活锂由哪些部分组成？",
        "金属锂沉积和剥离的库仑效率用什么容量计算？",
        "无负极锂金属电芯的负极侧在初始状态有什么特点？",
        "电极容量配比 N/P 代表什么，1:1 能否泛化？",
        "对贫液锂金属电芯，如何按容量比较电解液用量？",
        "滴定气相色谱在失活金属锂表征中能定量什么？",
    ]
    for split, pairs in (("train", zip(corpus[:4], questions[:4])), ("val", zip(corpus[4:], questions[4:]))):
        rows = [{"id": row["topic"], "split": split, "public": {"question": question},
                 "expected": {"answer": row["answer"], "citations": [row["doi"]]}} for row, question in pairs]
        (root / f"{split}.jsonl").write_bytes(b"".join(canonical(row) + b"\n" for row in rows))
    write_json(root / "benchmark.json", {"format": VALIDATION_BENCHMARK_FORMAT, "benchmark_id": "battery-literature",
               "version": f"literature-{version[:16]}", "splits": {"train": "train.jsonl", "val": "val.jsonl"},
               "grading": {"method": "json_fields"}, "context": {"database_revision": version}})


class BenchmarkExport(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        if self.headers.get("Authorization") != f"Bearer {self.server.token}":
            self.send_error(401)
            return
        if self.path != self.server.export_path:
            self.send_error(404)
            return
        with closing(sqlite3.connect(self.server.database)) as db:
            payload, = db.execute("SELECT payload FROM benchmark_export").fetchone()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def import_benchmark(root, corpus, revision, env, platform):
    source = root / "benchmark-source"
    source.mkdir()
    write_benchmark(source, corpus, revision)
    manifest = json.loads((source / "benchmark.json").read_bytes())
    name, version = manifest["benchmark_id"], manifest["version"]
    ref = f"{name}@{version}"
    prefix = platform.read_text(encoding="utf-8")
    section = f'\n[benchmarks.{json.dumps(ref)}.source]\n'
    directory_config = prefix + section + 'adapter = "directory@v1"\npath = "benchmark-source"\n'
    platform.write_text(directory_config, encoding="utf-8")
    registered = cli(env, "benchmark", "import", "--ref", ref)
    assert registered["state"] == "registered" and registered["splits"] == {"train": 4, "val": 2}
    cases = {split: [json.loads(line) for line in (source / path).read_bytes().splitlines()]
             for split, path in manifest["splits"].items()}
    database = root / "benchmark-source.sqlite3"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE benchmark_export (payload BLOB)")
        db.execute("INSERT INTO benchmark_export VALUES (?)", (canonical({"manifest": manifest, "cases": cases}),))
    with serving(ThreadingHTTPServer(("127.0.0.1", 0), BenchmarkExport)) as server:
        server.database, server.token = database, env["RSI_BATTERY_DEMO_TOKEN"]
        server.export_path = f"/v1/benchmarks/{name}/versions/{version}"
        platform.write_text(prefix + section + f'''adapter = "http-export@v1"
base_url = "http://127.0.0.1:{server.server_port}"
token_env = "RSI_BATTERY_DEMO_TOKEN"
''', encoding="utf-8")
        remote = cli(env, "benchmark", "import", "--ref", ref)
    assert remote == {**registered, "state": "existing"}
    shown = cli(env, "benchmark", "show", name, version)
    assert shown["lock"]["package_digest"] == registered["package_digest"]
    # Changing just the train data may never overwrite a registered version.
    train_path = source / "train.jsonl"
    original = train_path.read_bytes()
    cases["train"][0]["expected"]["answer"] = "changed reference"
    train_path.write_bytes(b"".join(canonical(row) + b"\n" for row in cases["train"]))
    platform.write_text(directory_config, encoding="utf-8")
    conflict = cli(env, "benchmark", "import", "--ref", ref, expect=1)
    assert "already locked to different content" in conflict["error"]
    train_path.write_bytes(original)
    source.rename(root / "benchmark-source-offline")
    return shown["lock"], {"directory": registered["state"], "http": remote["state"]}


def assert_archive(root):
    traces = [json.loads(path.read_bytes()) for path in (root / "search" / "traces").glob("*.json")]
    assert traces
    for record in traces:
        trace = record["trace"]
        assert trace["format"] == CANONICAL_TRACE_FORMAT
        assert set(trace["coverage"]) == {"run", "model", "execution", "artifacts"}
        runtime, = [item for item in trace["events"] if item["type"] == "runtime.started"]
        assert runtime["data"]["session_id"] == record["receipt"]["session_id"]
        assert record["output"]["content"]["value"]["answer"]
        assert record["usage"]["total_tokens"] > 0
        assert trace["extensions"]["database_revision"]
        tool_requests = [item for item in trace["events"] if item["type"] == "call.request"
                         and item["data"]["kind"] == "tool"]
        assert tool_requests and tool_requests[0]["data"]["requested_by_call_id"]
        tool_output, = [item["data"]["output"]["value"] for item in trace["events"]
                        if item["type"] == "call.result" and item["data"]["kind"] == "tool"]
        assert json.loads(tool_output)["doi"].startswith("10.")
        assert any(item["type"] == "harness.used" for item in trace["events"])
        report, = [a for a in trace["attachments"] if a["artifact_id"] == "research-answer"]
        assert (root / "search" / "artifacts" / report["sha256"]).is_file()
    return len(traces)


def assert_replay_benchmark_lock(root, config, bundle, env, benchmark_lock, platform):
    source = root / "benchmark-source-offline"
    alternate = root / "benchmark-alternate"
    alternate.mkdir()
    manifest = json.loads((source / "benchmark.json").read_bytes())
    original_id = manifest["benchmark_id"]
    manifest["benchmark_id"] = f"{original_id}-alternate"
    write_json(alternate / "benchmark.json", manifest)
    for path in manifest["splits"].values():
        (alternate / path).write_bytes((source / path).read_bytes())
    reference = f'{manifest["benchmark_id"]}@{manifest["version"]}'
    registration = f'\n[benchmarks.{json.dumps(reference)}.source]\nadapter = "directory@v1"\npath = "benchmark-alternate"\n'
    with platform.open("a", encoding="utf-8") as stream:
        stream.write(registration)
    imported = cli(env, "benchmark", "import", "--ref", reference)
    assert imported["dataset_digest"] == benchmark_lock["dataset_digest"]
    other_config = config.with_name("experiment-alternate.toml")
    other_config.write_text(config.read_text().replace(f'{original_id}@', f'{manifest["benchmark_id"]}@'))
    rejected = cli(env, "replay", other_config, bundle, "--output", root, "--run-id", "wrong-benchmark", expect=1)
    assert "frozen Benchmark identity or digest" in rejected["error"], rejected


def run(args):
    root = args.output.resolve()
    root.mkdir(parents=True)
    binary = args.runtime.resolve()
    version = subprocess.check_output([str(binary), "--version"], text=True, timeout=15).strip()
    if version != "1.18.31":
        raise ValueError(f"Expected OpenCode 1.18.31, got {version}")
    plugin = args.modules / "@opencode-ai/plugin/package.json"
    if json.loads(plugin.read_bytes()).get("version") != version:
        raise ValueError(f"Expected OpenCode plugin dependencies for {version}")
    with binary.open("rb") as stream:
        artifact = hashlib.file_digest(stream, "sha256").hexdigest()
    origin, editor = root / "origin.git", root / "editor"
    origin.mkdir()
    editor.mkdir()
    git(origin, "init", "--bare", "-b", "main")
    git(editor, "init", "-b", "main")
    token = secrets.token_hex(18)
    platform = root / "platform.toml"
    env = {**os.environ, "RSI_BATTERY_DEMO_TOKEN": token, "GIT_TERMINAL_PROMPT": "0", "RSI_CONFIG": str(platform)}
    namespace = {"business_id": "battery-research", "harness_id": "literature"}
    repository = HarnessRepository(str(origin), **namespace)
    runtime = {"family": "opencode", "version": version, "artifact_digest": artifact}
    files = {RULE: BASE}
    resource = {"component": "instructions_rules", "path": RULE, "selector": []}
    _, baseline = seed_git_demo(root, editor, env, repository, runtime, files, [resource])
    revision = catalog_revision("opencode", version)
    binding = Binding(namespace["business_id"], "battery.v1", "battery.opencode", "opencode", version,
                      BUNDLE_PROTOCOL, revision, "literature")
    write_json(root / "reflection.json", [{"contains": "harness.used", "message": {"content": f"```\n{BETTER}\n```"}}])
    config = root / "experiment.toml"
    with serving(ThreadingHTTPServer(("127.0.0.1", 0), ResearchModel)) as provider:
        with ThreadingHTTPServer(("127.0.0.1", 0), ResearchHTTP) as server, serving(server):
            server.business = ResearchBusiness(root / "business", token, runtime_identity(binding, artifact), namespace,
                                              baseline, binary, args.modules,
                                              f"http://127.0.0.1:{provider.server_port}/v1", "research-fixture")
            platform.write_text(f"""schema = "rsi.platform-config.v1"
[storage]
state_dir = "."
[defaults]
worker = "fixture@v1"
[defaults.budget]
max_trials = {18 * args.validation_repeats}
max_proposals = 1
max_parallel_trials = 2
[defaults.validation]
repeats = {args.validation_repeats}
[businesses."battery-staging@v1"]
agent_id = "{binding.agent_id}"
deployment_revision = "{binding.business_revision}"
default_slot = "literature"
[businesses."battery-staging@v1".connection]
adapter = "http@v1"
base_url = "http://127.0.0.1:{server.server_port}"
token_env = "RSI_BATTERY_DEMO_TOKEN"
poll_seconds = 0.04
[businesses."battery-staging@v1".slots.literature]
harness_repository = "research-harness@v1"
harness_id = "{namespace['harness_id']}"
expected_runtime = "opencode@{version}"
[harness_repositories."research-harness@v1"]
repository = {json.dumps(str(origin))}
allowed_namespaces = ["{binding.agent_id}/{namespace['harness_id']}"]
[workers."fixture@v1"]
mode = "chat-fixture"
proposal_file = "reflection.json"
[optimizer_artifacts."gepa@v1"]
source_archive = {json.dumps(str(args.source.resolve()))}
""", encoding="utf-8")
            benchmark_lock, imports = import_benchmark(root, server.business.corpus, server.business.database_revision, env, platform)
            config.write_text(f"""schema = "rsi.experiment.v1"
business = "battery-staging@v1"
benchmark = {json.dumps(benchmark_lock["benchmark_id"] + "@" + benchmark_lock["version"])}
optimizer = "gepa@v1"
[[targets]]
id = {json.dumps(resource_id("instructions_rules", RULE))}
operation = "replace_text"
[parameters]
reflection_minibatch_size = 2
""", encoding="utf-8")
            lock = root / "reviewed.lock.json"
            refs_before = git(origin, "show-ref")
            preflight = cli(env, "preflight", config, "--write-lock", lock)
            assert preflight["benchmark"]["lock"] == benchmark_lock
            assert preflight["benchmark"]["validation_repeats"] == args.validation_repeats
            original = config.read_text(encoding="utf-8")
            config.write_text(original + "\n[budget]\nmax_parallel_trials = 1\n", encoding="utf-8")
            stale = cli(env, "run", "--lock", lock, "--output", root, "--run-id", "stale", expect=1)
            assert "conditions changed since preflight" in stale["error"]
            assert not (root / "stale").exists() and git(origin, "show-ref") == refs_before
            config.write_text(original, encoding="utf-8")
            changed = platform.read_text(encoding="utf-8").replace('path = "benchmark-source"', 'path = "archived-source"')
            platform.write_text(changed + '\n[businesses."battery-staging@v1".slots.unused]\nharness_id = "unused"\n', encoding="utf-8")
            from_lock = {key: value for key, value in env.items() if key != "RSI_CONFIG"}
            search = cli(from_lock, "run", "--lock", lock, "--run-id", "search")
            assert search["state"] == "accepted", search
            assert search["baseline_mean"] == 0.5 and search["candidate_mean"] == 1.0, search
            runs = root / "runs"
            archived = assert_archive(runs)
            actual_lock = json.loads((runs / "search" / "experiment.lock.json").read_bytes())
            assert actual_lock["benchmark"]["snapshot"] == benchmark_lock
            assert actual_lock["lock_digest"] == preflight["lock_digest"]
            assert git(origin, "show-ref") == refs_before
            assert actual_lock["harness"]["repository_registration"]["ref"] == "research-harness@v1"
            assert actual_lock["harness"]["repository"] == str(origin)
            assert token not in (runs / "search" / "experiment.lock.json").read_text(encoding="utf-8")
            index = json.loads((runs / "search" / "artifact-index.json").read_bytes())
            assert index["lock_digest"] == actual_lock["lock_digest"] and index["candidates"]
            kinds = {entry["kind"] for entry in index["artifacts"]}
            assert {"business-trace", "business-attachment", "assessment"} <= kinds
            validation = json.loads((runs / "search" / "validation-report.json").read_bytes())
            assert validation["validation_repeats"] == args.validation_repeats
            if args.validation_repeats > 1:
                for row in validation["baseline"] + validation["candidate"]:
                    assert len({item["request_id"] for item in row["repetitions"]}) == args.validation_repeats
                    assert all(item["reused"] for item in row["repetitions"])
            bundle = runs / "search" / "harness-bundle.json"
            # Moving the registered URL after the run must neither redirect publication nor historical replay.
            alternate_repo = root / "relocated.git"
            platform.write_text(platform.read_text(encoding="utf-8").replace(str(origin), str(alternate_repo)), encoding="utf-8")
            release = cli(env, "publish", runs / "search", "--version", "v1")
            assert not git(origin, "for-each-ref", "refs/heads/experiments")
            replay = cli(env, "replay", config, bundle, "--git-commit", release["git_commit"],
                         "--output", root, "--run-id", "sha-replay")
            assert replay["score"] == 1.0, replay
            assert not alternate_repo.exists()
            assert_replay_benchmark_lock(root, config, bundle, env, benchmark_lock, platform)
    report = {"benchmark": benchmark_lock, "benchmark_imports": imports, "runtime": version, "search": search, "release": release,
              "replay": replay, "archived_traces": archived}
    write_json(root / "demo-report.json", report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("runtime", "source", "output"):
        parser.add_argument("--" + flag, required=True, type=Path)
    parser.add_argument("--modules", required=True, type=lambda value: Path(value).resolve())
    parser.add_argument("--validation-repeats", type=int, default=1)
    print(json.dumps(run(parser.parse_args()), ensure_ascii=False, indent=2))
