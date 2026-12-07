"""Task-independent separation of score recovery from diagnosis and behavior quality."""
from __future__ import annotations

import os
from collections.abc import Mapping
from harnesslens.core.artifacts import content_digest


GOAL_TYPES = {"score_recovery", "behavior_quality", "diagnostic"}
RECOVERY_FIELDS = ("success_condition", "mechanism", "verification")
GOAL_GUIDANCE = """
Classify each candidate with objective_type=score_recovery|behavior_quality|diagnostic.
A score_recovery candidate also needs recovery_plan={success_condition,mechanism,verification}:
identify the public task-success requirement it can recover, the concrete action that can
produce a supported correct output/required task result, and observable evidence checking that
result. Connect this mechanism to the supplied promotion metric; a more cautious or shorter
execution, more explanation, a successful file write, or withholding a guess is not by itself
a task-success recovery. Do not promise a hidden answer or infer a grading rule from failure.
Abstention can be a recovery when an explicit task-success criterion calls for it; generic
"do not guess" guidance alone does not establish that withholding the requested result improves
the objective. Keep useful behavior_quality/diagnostic ideas in the record, without relabeling
them as score recovery to obtain a rollout. Do not invent a correction when evidence is missing.
""".strip()


def gate_enabled(name: str) -> bool:
    value = os.environ.get(name, "on").strip().lower()
    if value not in {"on", "off"}:
        raise ValueError(f"{name} must be on or off")
    return value == "on"


def objective_gate_enabled() -> bool:
    return gate_enabled("HAI_CANDIDATE_OBJECTIVE_GATE")


def behavior_gate_enabled() -> bool:
    return gate_enabled("HAI_PREFLIGHT_BEHAVIOR_GATE")


def integrated_screen_enabled() -> bool:
    return (behavior_gate_enabled() and gate_enabled("HAI_INTEGRATED_SCREEN_PILOT")
            and os.environ.get("HAI_CONFIRMATION_MODE", "always").strip().lower() == "always")


def behavior_review_cost() -> int:
    return int(behavior_gate_enabled())


def validate_goal_shape(candidate: Mapping) -> None:
    if not isinstance(candidate, Mapping):
        raise ValueError("candidate goal must be an object")
    kind = candidate.get("objective_type")
    if not isinstance(kind, str) or kind not in GOAL_TYPES:
        raise ValueError("candidate objective_type must classify score recovery, behavior quality or diagnosis")
    if kind == "score_recovery":
        plan = candidate.get("recovery_plan")
        if not isinstance(plan, Mapping) or any(
            not isinstance(plan.get(field), str) or not plan[field].strip()
            for field in RECOVERY_FIELDS
        ):
            raise ValueError("score recovery requires success_condition, mechanism and verification")


def goal_readiness(candidate: Mapping) -> tuple[bool, str]:
    try:
        validate_goal_shape(candidate)
    except ValueError as exc:
        return False, str(exc)
    if candidate["objective_type"] != "score_recovery":
        return False, "Retained as diagnosis/behavior quality; no task-success recovery mechanism declared."
    return True, "Declared recovery plan still requires evidence-based Main admission."


def partition_goal_portfolio(portfolio, *, failed_refs=(), attempted_ids=(), goal_review_used=False):
    eligible, deferred = [], []
    failed = set(failed_refs)
    attempted = set(attempted_ids)
    review_used = goal_review_used
    for item in portfolio:
        candidate = item["candidate"]
        ready, reason = goal_readiness(candidate)
        ref = _divergence_citation(candidate).get('evidence_ref')
        plan = candidate.get('recovery_plan')
        if ready:
            eligible.append(item)
        elif (not review_used and candidate['id'] not in attempted
              and item.get('side') == 'adjustment' and candidate.get('objective_type') == 'behavior_quality'
              and candidate.get('_verified_adjustment_anchor') is True
              and ref in failed and ref in item.get('evidence_refs', ())
              and isinstance(plan, Mapping) and all(isinstance(plan.get(field), str) and plan[field].strip()
                                                    for field in RECOVERY_FIELDS)):
            eligible.append({**item, 'goal_review_failure_ref': ref})
            review_used = True
        else:
            deferred.append({"candidate_id": str(item["candidate"]["id"]),
                             "objective_type": item["candidate"].get("objective_type", "unclassified"),
                             "status": "deferred", "reason": reason})
    return eligible, deferred


def repeated_mechanism_identity(candidate):
    anchor = candidate.get('first_divergence') or {}
    if not isinstance(anchor, Mapping):
        return None
    citation = _divergence_citation(candidate)
    plan = candidate.get('recovery_plan') or {}
    plan = plan if isinstance(plan, Mapping) else {}
    task = citation.get('task_id')
    step = anchor.get('intervention_before')
    mechanism = anchor.get('alternative_action') or plan.get('mechanism') or candidate.get('intervention_point')
    if not all(isinstance(value, str) and value.strip() for value in (task, step, mechanism)):
        return None
    return {'key': content_digest([task, ' '.join(step.casefold().split()),
                                   ' '.join(mechanism.casefold().split())]),
            'evidence_ref': citation.get('evidence_ref')}


def _divergence_citation(candidate):
    anchor = candidate.get('first_divergence')
    citation = anchor.get('citation') if isinstance(anchor, Mapping) else None
    return citation if isinstance(citation, Mapping) else {}


def validate_goal_admission(admission: Mapping) -> bool:
    state = admission.get("objective_state")
    reason = admission.get("objective_reason")
    if not isinstance(state, str) or state not in {"supported", "unsupported", "unknown"} or not isinstance(reason, str) or not reason.strip():
        raise ValueError("admission requires objective_state and evidence-based objective_reason")
    return state == "supported"
