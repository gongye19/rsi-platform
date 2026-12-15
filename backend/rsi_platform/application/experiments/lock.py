"""Freeze and compare the resolved inputs of a single experiment."""
from __future__ import annotations

import json
import hashlib
from importlib.resources import files
from pathlib import Path

from rsi_platform.protocols.model import digest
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
                components[name] = hashlib.sha256(path.read_bytes()).hexdigest()

    for name in ("application", "integrations", "protocols", "infrastructure"):
        include(root.joinpath(name), name + "/")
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
    registrations = experiment.registrations
    manifest = source.baseline.manifest
    business = experiment.data["business"]
    lock = {
        "schema": LOCK_SCHEMA,
        **({"config_entry": "platform.toml"} if experiment.platform else {}),
        "config_digest": experiment.config_digest,
        "business": {**registrations.get("business", {}), "binding": decision["binding"],
                     "connector": business.get("adapter", "http"), "trace_format": settings.source_trace_format,
                     "protocol": "rsi.business-trace.v2",
                     "endpoint_digest": digest(required_text(business, "url"))},
        "harness": {"runtime_lock": decision["runtime_lock"], "git": source.identity,
                    "repository": source.repository.repository, "baseline_ref": source.baseline_ref,
                    **({"repository_registration": registrations["harness_repository"]}
                       if "harness_repository" in registrations else {}),
                    "baseline_stage": manifest["origin"]["stage"], "baseline_version": manifest["origin"].get("version"),
                    "baseline_selection": "explicit" if experiment.data["git"].keys() & {"baseline", "baseline_commit"} else "active"},
        "benchmark": {**registrations.get("benchmark", {}), "snapshot": decision.get("benchmark_lock"),
                      "package_digest": decision["benchmark_package_digest"], "method": settings.benchmark.method},
        "optimizer": {**decision["optimizer_registration"], "author": decision["author_optimizer"],
                      "worker": {**registrations.get("worker", {}), **decision["worker"]},
                      "parameters": decision["parameters"]},
        "targets": decision["native_selection"],
        "execution": {"platform_build": _platform_build(),
                      "max_trials": settings.max_trials, "max_proposals": settings.max_proposals,
                      "max_parallel_trials": settings.max_parallel_trials, "validation_repeats": settings.validation_repeats,
                      "validation_min_correct_delta": settings.validation_min_correct_delta,
                      "validation_trial_score_delta": settings.validation_trial_score_delta,
                      "capture": capture_policy(experiment.data)},
        "decision": decision,
    }
    return {**lock, "lock_digest": digest(lock), "source_config": str(experiment.path),
            **({"source_platform_config": str(experiment.platform.path)} if experiment.platform else {})}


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
