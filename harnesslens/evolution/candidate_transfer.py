"""Ground a learned mechanism on a different failed TRAIN task, before editing."""
from collections.abc import Mapping


DEFER_REASONS = {"not_applicable", "too_late", "missing_evidence", "control_at_risk", "unsupported_objective"}


def resolve_transfer(output, *, record, evidence_to_task, outcomes, train_tasks, parent_version):
    mapping = output.get("transfer")
    if not isinstance(mapping, Mapping):
        raise ValueError("transfer-pending candidate requires a grounded transfer mapping")
    if mapping.get("parent_version") != parent_version:
        raise ValueError("transfer mapping has a stale parent version")
    source, target = mapping.get("source_ref"), mapping.get("target_ref")
    if not isinstance(source, str) or source not in record["evidence_refs"] or outcomes.get(source) != "pass":
        raise ValueError("transfer source must cite this candidate's successful TRAIN evidence")
    if not isinstance(target, str) or outcomes.get(target) != "fail":
        raise ValueError("transfer target must cite an observed failed TRAIN trial")
    source_task, target_task = evidence_to_task.get(source), evidence_to_task.get(target)
    if not source_task or target_task not in set(train_tasks) or source_task == target_task:
        raise ValueError("transfer source and target must be distinct frozen TRAIN tasks")
    request = output.get("rollout_request") or {}
    selected = set(request.get("task_ids") or [])
    if not {source_task, target_task}.issubset(selected):
        raise ValueError("transfer rollout must exercise both the failed target and source control")
    for field in ("pre_failure_gap", "mechanism", "falsifying_observation"):
        if not isinstance(mapping.get(field), str) or not mapping[field].strip():
            raise ValueError(f"transfer mapping requires {field}")
    if (output.get("admission") or {}).get("failure_ref") != target:
        raise ValueError("transfer admission must assess the mapped failed trial")
    return [target_task]


def validate_search_disposition(output, *, available, parent_version, evidence_to_task, outcomes):
    """A supported decision to stop is not malformed output or a failed rollout."""
    if output.get("decision") != "no_supported_candidate" or output.get("parent_version") != parent_version:
        raise ValueError("search disposition requires the current parent version")
    records = {item["candidate"]["id"]: item for item in available}
    rows = output.get("dispositions")
    if not isinstance(rows, list) or len(rows) != len(records):
        raise ValueError("search disposition must account for every offered candidate")
    seen = set()
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("search disposition must be an object")
        identity = row.get("candidate_id")
        if not isinstance(identity, str) or identity not in records or identity in seen:
            raise ValueError("search disposition has an unknown or duplicate candidate")
        seen.add(identity)
        if row.get("state") not in DEFER_REASONS or not isinstance(row.get("reason"), str) or not row["reason"].strip():
            raise ValueError("search disposition requires a concrete non-admission reason")
        refs = row.get("evidence_refs")
        if not isinstance(refs, list) or not refs or any(not isinstance(ref, str) or ref not in evidence_to_task for ref in refs):
            raise ValueError("search disposition requires supplied TRAIN evidence")
        if records[identity].get("transfer_pending") and not any(outcomes.get(ref) == "fail" for ref in refs):
            raise ValueError("transfer disposition must inspect a possible failed target")
        if not records[identity].get("transfer_pending"):
            record = records[identity]
            targets = set(record.get("conversion_task_ids") or [])
            related = set(record.get("evidence_refs") or []) | {
                ref for ref, task in evidence_to_task.items() if task in targets}
            if not any(ref in related and outcomes.get(ref) == "fail" for ref in refs):
                raise ValueError("search disposition must cite this candidate's failed target evidence")
