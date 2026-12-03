from __future__ import annotations

import os
from pathlib import Path

from harnesslens.core.artifacts import read_json, write_json
from harnesslens.evolution.candidate_goal import objective_gate_enabled, behavior_gate_enabled, integrated_screen_enabled


def evolution_options(run_root: str | Path) -> dict:
    """Freeze algorithm choices separately from the source fingerprint."""
    options = {
        "schema": "harnesslens.evolution-options.v1",
        "analysis_batch_size": _integer("HAI_ANALYSIS_BATCH_SIZE", 4, minimum=1),
        "analysis_batch_bytes": _integer("HAI_ANALYSIS_BATCH_BYTES", 64000, minimum=1),
        "evidence_transport": "paged-train-v1",
        "candidate_transfer_mode": _choice("HAI_CANDIDATE_TRANSFER_MODE", "grounded", {"grounded", "legacy"}),
        "diagnostic_strategy": _choice("HAI_DIAGNOSTIC_STRATEGY", "incremental", {"incremental", "legacy"}),
        "diagnostic_max_steps": _integer("HAI_DIAGNOSTIC_MAX_STEPS", 12, minimum=1),
        "diagnostic_token_limit": _integer("HAI_DIAGNOSTIC_TOKEN_LIMIT", 2_000_000),
        "candidate_objective_gate": objective_gate_enabled(),
        "preflight_behavior_gate": behavior_gate_enabled(),
        "integrated_screen_pilot": integrated_screen_enabled(),
        "behavior_evidence_max_bytes": _integer("HAI_BEHAVIOR_EVIDENCE_MAX_BYTES", 8 * 1024 * 1024, minimum=1),
        "diagnostic_creation_limit": _integer("HAI_DIAGNOSTIC_CREATION_LIMIT", 6),
        "diagnostic_problem_limit": _integer("HAI_DIAGNOSTIC_PROBLEM_LIMIT", 3),
        "diagnostic_task_limit": _integer("HAI_DIAGNOSTIC_TASK_LIMIT", 3, minimum=1),
        "proposal_parent_mode": _choice(
            "HAI_PROPOSAL_PARENT_MODE", "independent", {"independent", "cumulative"}
        ),
        "post_analysis_scope": _choice("HAI_POST_ANALYSIS_SCOPE", "relevant", {"relevant", "all"}),
    }
    path = Path(run_root) / "evolution_options.json"
    recorded = read_json(path)
    if recorded is not None and recorded != options:
        raise RuntimeError("evolution options differ from the frozen run configuration")
    if recorded is None:
        write_json(path, options)
    return options


def _integer(name: str, default: int, *, minimum: int = 0) -> int:
    value = int(os.environ.get(name, default))
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


def _choice(name: str, default: str, choices: set[str]) -> str:
    value = os.environ.get(name, default).strip()
    if value not in choices:
        raise ValueError(f"{name} must be one of {sorted(choices)}")
    return value
