"""The business service's own isolated OpenCode launcher and evidence collector."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent
COMPONENT_PROTOCOL = "harnesslens.opencode-components.v1"
SESSION_ID = re.compile(r"ses_[A-Za-z0-9]+")
BASE_ENV = {
    "PATH": os.environ.get("PATH", os.defpath),
    "LC_ALL": "en_US.UTF-8",
    "NO_PROXY": "127.0.0.1,localhost",
}


@dataclass(frozen=True)
class OpenCodeRuntime:
    version: str
    binary: Path
    npm_archive: Path
    npm_sha256: str


def load_runtime():
    path = Path(os.environ.get("BUSINESS_OPENCODE_CONFIG", ROOT / "opencode.toml")).resolve()
    settings = tomllib.loads(path.read_text(encoding="utf-8"))["opencode"]
    version = settings["version"]
    if (not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", version)
            or tuple(map(int, version.split("."))) < (1, 18, 31)):
        raise ValueError("A stable release of OpenCode 1.18.31 or newer is required")
    binary = Path(os.environ.get("OPENCODE_BINARY") or path.parent / settings["binary"]).resolve()
    if not binary.is_file():
        raise RuntimeError(f"Stage OpenCode at {binary} or set OPENCODE_BINARY")
    npm_archive = (path.parent / settings["npm_archive"]).resolve()
    digest = settings["npm_sha256"]
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("npm_sha256 must be a SHA-256 digest")
    return OpenCodeRuntime(version, binary, npm_archive, digest)


def bootstrap_native_packages(settings):
    """Use an offline bundle of OpenCode's native JavaScript dependencies."""
    runtime = ROOT / "runtime"
    archive = settings.npm_archive
    if not archive.is_file():
        raise RuntimeError(f"Stage the pinned OpenCode npm bundle at {archive}")
    if hashlib.sha256(archive.read_bytes()).hexdigest() != settings.npm_sha256:
        raise RuntimeError("OpenCode npm bundle digest mismatch")
    runtime.mkdir(exist_ok=True)
    cache = runtime / f"npm-{settings.version}-{settings.npm_sha256}"
    with (runtime / "npm.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        marker = cache / "ready"
        if not marker.is_file():
            cache.mkdir(exist_ok=True)
            with tarfile.open(archive) as packages:
                packages.extractall(cache, filter="data")
            manifest = json.loads((cache / "node_modules/@opencode-ai/plugin/package.json").read_text())
            if manifest.get("version") != settings.version:
                raise RuntimeError("Offline OpenCode plugin does not match the configured version")
            marker.touch()
    return cache / "node_modules"


def seed_native_packages(directory, node_modules, version):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "node_modules").symlink_to(node_modules, target_is_directory=True)
    (directory / "package.json").write_text(json.dumps({
        "private": True, "type": "module", "dependencies": {"@opencode-ai/plugin": version},
    }), encoding="utf-8")
    (directory / "package-lock.json").write_text(json.dumps({
        "lockfileVersion": 3, "packages": {"": {"dependencies": {"@opencode-ai/plugin": version}}},
    }), encoding="utf-8")


def local_model_command(command, provider_port=None):
    # The local demo places an OS-level outbound limit on macOS. Linux hosts
    # can put the business process in their own sandbox/network policy.
    sandbox = Path("/usr/bin/sandbox-exec")
    if not sandbox.is_file():
        return command
    profile = "(version 1) (allow default) (deny network-outbound)"
    if provider_port is not None:
        profile += f' (allow network-outbound (remote tcp "localhost:{provider_port}"))'
    return [sandbox, "-p", profile, *command]


def bundle_digest(files):
    canonical = json.dumps(files, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_bundle(files, digest, policy):
    if (not isinstance(files, dict) or set(files) != {"home", "project"}
            or files["home"] != {} or not isinstance(files["project"], dict)
            or set(files["project"]) != {"AGENTS.md"}
            or not isinstance(files["project"]["AGENTS.md"], str)):
        raise ValueError("The business accepts only project AGENTS.md")
    if bundle_digest(files) != digest:
        raise ValueError("Harness file digest mismatch")
    if policy is None:
        return
    if not isinstance(policy, dict):
        raise ValueError("component_policy must be an object")
    allowed = policy.get("effective_allowed", policy.get("allowed", ["instructions_rules"]))
    denied = policy.get("denied", [])
    if not isinstance(allowed, list) or not isinstance(denied, list):
        raise ValueError("Invalid component policy")
    permitted = (("instructions_rules" in allowed or "*" in allowed)
                 and not {"instructions_rules", "*"}.intersection(denied))
    if files["project"]["AGENTS.md"].strip() and not permitted:
        raise ValueError("This request's policy does not allow AGENTS.md instructions")


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def prepare_run(workspace, files, provider_port, ledger, node_modules, version, *, model, local_token):
    # All paths and executable code are owned by the business service. Request
    # content supplies only the accepted version of AGENTS.md.
    runtime = workspace / ".runtime"
    config_dir = runtime / "native"
    tool_dir = config_dir / "tools"
    tool_dir.mkdir(parents=True)
    shutil.copyfile(ROOT / "tools/invoice_lookup.ts", tool_dir / "invoice_lookup.ts")
    observer = config_dir / "observer.mjs"
    shutil.copyfile(ROOT / "tools/observer.mjs", observer)
    (runtime / "invoice-ledger.json").write_text(json.dumps(ledger), encoding="utf-8")
    instructions = workspace / "AGENTS.md"
    instructions.write_text(files["project"]["AGENTS.md"], encoding="utf-8")

    config = {
        "model": f"business/{model}",
        "small_model": f"business/{model}",
        "enabled_providers": ["business"],
        "provider": {
            "business": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Business model gateway",
                "options": {"baseURL": f"http://127.0.0.1:{provider_port}/v1", "apiKey": local_token},
                "models": {model: {"name": model, "limit": {"context": 32000, "output": 1024}}},
            },
        },
        "agent": {"build": {"steps": 4}},
        "compaction": {"auto": False, "prune": False},
        "permission": {"*": "deny", "invoice_lookup": "allow"},
        "instructions": [str(instructions)],
        "plugin": [observer.as_uri()],
    }
    config_file = runtime / "opencode.json"
    config_file.write_text(json.dumps(config), encoding="utf-8")
    directories = {
        "HOME": runtime / "home",
        "XDG_CONFIG_HOME": runtime / "config",
        "XDG_DATA_HOME": runtime / "data",
        "XDG_CACHE_HOME": runtime / "cache",
        "XDG_STATE_HOME": runtime / "state",
        "TMPDIR": runtime / "tmp",
    }
    for directory in directories.values():
        directory.mkdir()
    for directory in (workspace, config_dir, directories["XDG_CONFIG_HOME"] / "opencode"):
        seed_native_packages(directory, node_modules, version)
    evidence = runtime / "business-events.jsonl"
    env = BASE_ENV | {key: str(value) for key, value in directories.items()} | {
        "OPENCODE_CONFIG": str(config_file),
        "OPENCODE_CONFIG_DIR": str(config_dir),
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "BUSINESS_OBSERVATION_PATH": str(evidence),
    }
    return env, evidence


def run_session(binary, workspace, env, prompt, provider_port, *, timeout=30):
    command = local_model_command([binary, "run", "--format", "json", "--dir", str(workspace), "--", prompt], provider_port)
    completed = subprocess.run(command, cwd=workspace, env=env, capture_output=True, timeout=timeout)
    stdout = workspace / "opencode.stdout.jsonl"
    stdout.write_bytes(completed.stdout)
    (workspace / "opencode.stderr.log").write_bytes(completed.stderr)
    completed.check_returncode()
    events = read_jsonl(stdout)
    if any(event.get("type") == "error" for event in events):
        raise ValueError("OpenCode returned an error event")
    sessions = {event["sessionID"] for event in events if "sessionID" in event}
    if len(sessions) != 1 or not SESSION_ID.fullmatch(session_id := sessions.pop()):
        raise ValueError("Run did not produce one OpenCode session")
    answer = "".join(event["part"]["text"] for event in events if event.get("type") == "text")
    return session_id, answer


def export_session(binary, workspace, env, session_id):
    command = local_model_command([binary, "export", session_id])
    completed = subprocess.run(command, cwd=workspace, env=env,
                               capture_output=True, check=True, timeout=20)
    path = workspace / "native-export.json"
    path.write_bytes(completed.stdout)
    exported = json.loads(completed.stdout)
    if exported["info"]["id"] != session_id:
        raise ValueError("OpenCode exported a different session")
    return exported["messages"]


def runtime_evidence(workspace, evidence, provider_trace, session_id):
    events = read_jsonl(evidence)
    config_events = [event for event in events if event["kind"] == "config_loaded"]
    tool_events = [event for event in events if event["kind"] == "tool_completed"]
    if not config_events or not any(event["session_id"] == session_id and event["tool"] == "invoice_lookup"
                                    for event in tool_events):
        raise ValueError("Missing native configuration or tool evidence")
    calls = read_jsonl(provider_trace)
    if not calls or not any(call["session_id"] == session_id for call in calls):
        raise ValueError("Missing actual model requests for this OpenCode session")
    if any(call["request_id"] != workspace.name or call["session_id"] not in {None, session_id} for call in calls):
        raise ValueError("Model call belongs to a different business request or OpenCode session")
    if any(not call["complete"] for call in calls):
        raise ValueError("Model gateway retained an incomplete exchange; inspect provider.jsonl")
    instruction_file = {"scope": "project", "path": "AGENTS.md",
                        "content": (workspace / "AGENTS.md").read_text(encoding="utf-8")}
    return calls, {
        "schema": "harnesslens.channel-load-report.v1",
        "harness": "opencode",
        "candidate_files": [instruction_file],
        "effective_config": config_events[-1]["config"],
        "native_component_events": [
            {k: v for k, v in event.items() if k != "config"} for event in events
        ],
        "tool_definitions": list({
            spec["function"]["name"]: spec["function"]
            for call in calls for spec in call["request"].get("tools", [])
            if spec["type"] == "function"
        }.values()),
        "verification_level": "runtime_callbacks",
        "native_evidence": {
            "events_sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
            "model_request_evidence": True,
        },
    }
