"""Freeze and compare the resolved inputs of a single experiment."""
from __future__ import annotations

import ast
import json
import hashlib
import tomllib
from importlib.resources import files
from pathlib import Path

from rsi_platform.protocols.model import digest
from rsi_platform.protocols.trace import CANONICAL_TRACE_FORMAT
from rsi_platform.protocols.validation import required_text

LOCK_SCHEMA = "rsi.experiment-lock.v1"
LOCK_FILE = "experiment.lock.json"
LOCK_METADATA = {"lock_digest", "source_config", "source_platform_config"}


def _platform_build() -> str:
    root = files("rsi_platform")
    components = {}
    def include(directory, prefix: str = "") -> None:
        for path in directory.iterdir():
            name = f"{prefix}{path.name}"
            if path.is_dir() and path.name != "__pycache__":
                include(path, name + "/")
            elif path.name.endswith(".py"):
                # The syntax tree omits comments and layout, so only behavior changes move the lock.
                components[name] = hashlib.sha256(ast.dump(ast.parse(path.read_bytes())).encode()).hexdigest()
            elif path.name.endswith(".toml"):
                components[name] = digest(tomllib.loads(path.read_text(encoding="utf-8")))

    include(root)
    return digest(components)


def capture_policy(data: dict) -> dict:
    capture = data.get("capture", {})
    if not isinstance(capture, dict) or capture.keys() - {"optimizer_debug", "optimizer_exports"}:
        raise ValueError("Invalid capture configuration")
    debug, exports = capture.get("optimizer_debug", False), capture.get("optimizer_exports", [])
    if type(debug) is not bool or not isinstance(exports, list) or not all(isinstance(item, str) and item for item in exports):
        raise ValueError("capture requires a boolean optimizer_debug and an array of optimizer export IDs")
    if len(exports) != len(set(exports)):
        raise ValueError("Duplicate optimizer export ID")
    return {"optimizer_debug": debug, "optimizer_exports": exports}


def make_lock(experiment, settings, decision: dict) -> dict:
    source = settings.git
    registered = experiment.registrations
    manifest = source.baseline.manifest
    business = experiment.business
    execution = {"max_proposals": settings.max_proposals, "capture": settings.capture}
    lock = {
        "schema": LOCK_SCHEMA,
        "config_entry": "platform.toml",
        "config_digest": experiment.config_digest,
        "business": {**registered["business"], "binding": decision["binding"]},
        "harness": {"runtime_lock": decision["runtime_lock"], "git": source.identity,
                    "repository": source.repository.repository, "baseline_ref": source.baseline_ref,
                    "repository_registration": registered["harness_repository"],
                    "baseline_stage": manifest["origin"]["stage"], "baseline_version": manifest["origin"].get("version"),
                    "baseline_selection": "explicit" if experiment.git.keys() & {"baseline", "baseline_commit"} else "active"},
        "optimizer": {**decision["optimizer_registration"], "author": decision["author_optimizer"],
                      "worker": {**registered["worker"], **decision["worker"]},
                      "parameters": decision["parameters"]},
        "targets": decision["native_selection"], "execution": execution, "decision": decision,
    }
    if decision.get("workflow") == "evidence":
        lock["workflow"] = "evidence"
    else:
        capabilities = settings.business_capabilities
        if capabilities:
            lock["business"]["capabilities_digest"] = digest({key: value for key, value in capabilities.items()
                                                               if key != "active_harness"})
            if capabilities.get("active_harness") is not None:
                lock["business"]["active_harness_commit"] = capabilities["active_harness"]["git_commit"]
        if "business_versions" in decision:
            lock["business"]["versions"] = decision["business_versions"]
        lock["business"].update(connector=business.get("adapter", "http"), trace_format=settings.source_trace_format,
                                protocol=CANONICAL_TRACE_FORMAT, endpoint_digest=digest(required_text(business, "url")))
        lock["benchmark"] = {**registered["benchmark"], "snapshot": decision["benchmark_lock"],
                             "package_digest": decision["benchmark_package_digest"], "method": settings.benchmark.method}
        execution.update(max_trials=settings.max_trials, max_parallel_trials=settings.max_parallel_trials,
                         validation_repeats=settings.validation_repeats,
                         validation_min_correct_delta=settings.validation_min_correct_delta,
                         validation_trial_score_delta=settings.validation_trial_score_delta)
    if "evidence" in decision:
        lock["evidence"] = decision["evidence"]
    execution["effective_config_digest"] = digest({"targets": lock["targets"], "parameters": decision["parameters"],
                                                    "trace_events": decision.get("trace_events"), "execution": execution})
    execution["platform_build"] = _platform_build()
    return {**lock, "lock_digest": digest(lock), "source_config": str(experiment.path),
            "source_platform_config": str(experiment.platform.path)}


def load_lock(path: Path) -> dict:
    lock = json.loads(path.read_bytes())
    if (not isinstance(lock, dict) or lock.get("schema") != LOCK_SCHEMA
            or digest({k: v for k, v in lock.items() if k not in LOCK_METADATA})
            != lock.get("lock_digest")):
        raise ValueError("Invalid experiment lock or lock digest")
    return lock


def verify_prepared_lock(expected: dict | None, actual: dict) -> None:
    if expected is not None and expected["lock_digest"] != actual["lock_digest"]:
        if expected.get("config_entry") != actual.get("config_entry"):
            raise ValueError("Experiment configuration entry changed. Generate a new preflight lock")
        fields = sorted(key for key in set(expected) | set(actual) if key not in LOCK_METADATA
                        and (key not in expected or key not in actual or digest(expected[key]) != digest(actual[key])))
        raise ValueError(f"Experiment conditions changed since preflight: {', '.join(fields)}")
