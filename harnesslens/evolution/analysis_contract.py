"""Shared analysis protocol and deterministic, lossless input batching."""
from __future__ import annotations

import os

from harnesslens.core.artifacts import canonical_json_bytes
from harnesslens.evolution.candidate_goal import GOAL_GUIDANCE

CAUSAL_FIELDS = ("observed_terminal_failure", "causal_hypothesis", "intervention_point", "expected_runtime_event", "falsifying_observation")

PLAN_FIELDS = ("channel_id", "operation", "experience_ids", "rationale")
CANDIDATE_PROTOCOL = {
    "objective_type": ["score_recovery", "behavior_quality", "diagnostic"],
    "recovery_plan_for_score_recovery": ["success_condition", "mechanism", "verification"],
    "goal_guidance": GOAL_GUIDANCE,
    "channel_plan": {"type": "nonempty array", "required_per_item": list(PLAN_FIELDS),
                     "experience_ids": "nonempty array of supplied experience IDs on EVERY item"},
    "causal_fields_when_required": list(CAUSAL_FIELDS),
    "validation": {"required": ["trigger", "out_of_scope", "preservation_check", "local_behavior_checks"]},
    "example_only_not_a_proposal": {
        **{field: "Describe the evidence-supported causal hypothesis, not an expected reward" for field in CAUSAL_FIELDS},
        "id": "illustration-only", "objective": "Preserve a verified result before optional work",
        "objective_type": "score_recovery",
        "recovery_plan": {"success_condition": "The task requires committing the supported result",
                          "mechanism": "Commit an already verified result before optional work consumes the budget",
                          "verification": "Inspect the delivered result and evidence supporting it, not the write call alone"},
        "channel_plan": [{"channel_id": "COPY_AN_ALLOWED_CHANNEL", "operation": "Describe the bounded change",
                          "experience_ids": ["COPY_A_SUPPLIED_EXPERIENCE_ID"],
                          "rationale": "Explain why this channel carries the hypothesis"}],
        "validation": {"trigger": "Required inputs verified, result not committed",
                       "out_of_scope": "Required inputs remain unverified",
                       "preservation_check": "Retain missing-input checks",
                       "local_behavior_checks": ["Commit the verified result before optional work"]}},
    "rules": "Never copy example identifiers. Never infer a channel from coverage. Empty channel_plan is invalid. Reference IDs in prose do not replace structured references.",
}


def validate_plan_shape(plans):
    if not isinstance(plans, list) or not plans:
        raise ValueError("Analyzer candidate requires at least one channel plan")
    for i, plan in enumerate(plans):
        if not isinstance(plan, dict):
            raise ValueError(f"channel_plan[{i}] must be an object")
        for field in PLAN_FIELDS:
            value = plan.get(field)
            if field == "experience_ids":
                valid = isinstance(value, list) and bool(value) and all(isinstance(x, str) and x.strip() for x in value)
            else:
                valid = isinstance(value, str) and bool(value.strip())
            if not valid:
                raise ValueError(f"channel_plan[{i}].{field} must be nonempty")


def bounded_batches(items, *, max_items=None, max_bytes=None):
    """No omissions or truncation; a single too-large item fails before a model call."""
    max_items = int(max_items if max_items is not None else os.environ.get("HAI_ANALYSIS_BATCH_SIZE", "4"))
    max_bytes = int(max_bytes if max_bytes is not None else os.environ.get("HAI_ANALYSIS_BATCH_BYTES", "64000"))
    if min(max_items, max_bytes) < 1:
        raise ValueError("analysis batch limits must be positive")
    batches, batch, size = [], [], 0
    for item in items:
        count = len(canonical_json_bytes(item))
        if count > max_bytes:
            raise ValueError("single analysis experience exceeds the input allowance; inspect/paginate its evidence")
        if batch and (len(batch) >= max_items or size + count > max_bytes):
            batches.append(batch); batch, size = [], 0
        batch.append(item); size += count
    if batch:
        batches.append(batch)
    return batches


def repair_payload(result):
    """Preserve the model draft for a bounded repair; never synthesize semantic fields."""
    if result is None or result.outcome != "malformed_output":
        return {}
    from harnesslens.harnesses.runner import parse_json_object
    from pathlib import Path
    try:
        draft = parse_json_object(Path(result.stdout_path).read_text())
    except (OSError, ValueError):
        return {"repair": {"error": result.validation_error, "draft_unavailable": True}}
    return {"repair": {"error": result.validation_error, "previous_output": draft,
                       "instruction": "Repair the exact invalid fields and coverage using supplied evidence. Preserve supported hypotheses. Do not replace the whole analysis with an empty candidate list. Missing channel/evidence decisions must be explicitly justified, never guessed from coverage."}}
