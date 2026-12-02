import json
from types import SimpleNamespace

import pytest

from harnesslens.core.artifacts import write_json, read_json
from harnesslens.evolution.analysis_contract import bounded_batches, validate_plan_shape, repair_payload
from harnesslens.evolution.analyzer import partition_adjustment_experiences
from harnesslens.evolution.evidence_access import paged_bundle, admission_evidence
from harnesslens.evolution.diagnostics import normalize_diagnostic_refs
from harnesslens.harnesses.runner import _stage_experience_read_files


def test_batches_bound_large_realistic_portfolio_without_losing_experiences():
    experiences = [{"id": str(i), "text": "a" * 20000} for i in range(81)]
    batches = partition_adjustment_experiences(experiences)
    assert len(batches) > 4
    assert [e for _, batch in batches for e in batch] == experiences
    assert all(len(json.dumps(batch).encode()) < 65000 for _, batch in batches)
    with pytest.raises(ValueError, match="single analysis"):
        bounded_batches([{"text": "a" * 70000}])


def test_invalid_server_plan_is_never_filled_from_coverage(tmp_path):
    with pytest.raises(ValueError, match="at least one"):
        validate_plan_shape([])
    draft = {"coverage": {"experience_ids": ["known"]}, "candidates": [{"channel_plan": []}]}
    path = tmp_path / "draft.json"; path.write_text(json.dumps(draft))
    result = SimpleNamespace(outcome="malformed_output", stdout_path=str(path), validation_error="empty channel_plan")
    payload = repair_payload(result)
    assert payload["repair"]["previous_output"] == draft
    assert payload["repair"]["error"] == "empty channel_plan"
    assert not repair_payload(SimpleNamespace(outcome="incomplete_trace"))


def test_large_message_pages_roundtrip_and_stay_inside_read_workspace(tmp_path):
    root = tmp_path / "run"; evidence = root / "experience"
    text = "中英visible-data" * 5000
    messages = [{"role": "tool", "content": text}]
    original = write_json(evidence / "baseline" / "task.json", {"task_id": "TRAIN", "query": "public", "trials": [{"evidence_id": "ref", "graded_submission": {"answer": "agent answer"}}]})
    target = paged_bundle(original, destination=evidence / "pages-input" / "task.json", messages_by_ref={"ref": messages})
    manifest = read_json(target)
    assert "unabridged_messages" not in manifest
    fragments = ["".join(read_json(page["path"])["message_json_fragments"]) for page in manifest["message_pages"]]
    assert json.loads("".join(fragments)) == messages[0]
    assert all(len(part) <= 12000 for part in fragments)
    job = root / "intelligent_jobs" / "job"; job.mkdir(parents=True)
    payload = {"task_bundle_paths": [str(target)]}
    _stage_experience_read_files(payload, root.resolve(), job)
    staged = read_json(payload["task_bundle_paths"][0])
    assert staged["trials"][0]["graded_submission"]["answer"] == "agent answer"
    assert all(str(job.resolve()) in page["path"] for page in staged["message_pages"])
    # Host files and credentials are never staged through arbitrary page paths.
    manifest["message_pages"][0]["path"] = str(write_json(tmp_path / "outside.json", {}))
    write_json(target, manifest)
    with pytest.raises(ValueError, match="run-owned"):
        _stage_experience_read_files({"task_bundle_paths": [str(target)]}, root.resolve(), job)


def test_independent_control_and_failed_target_both_have_real_evidence(tmp_path):
    sources = []
    for task, reward in [("target", 0), ("control", 1)]:
        sources.append(str(write_json(tmp_path / "experience" / "baseline" / (task + ".json"), {
            "task_id": task, "trials": [{"evidence_id": task + "-ref", "reward": reward,
              "graded_submission": {"answer": "actual agent output"},
              "tool_interactions": [{"tool": "read", "observed_result": task + " visible result"}]}]})))
    result = admission_evidence(tmp_path, {"task_bundle_paths": sources})
    assert {read_json(p)["task_id"] for p in result} == {"target", "control"}
    for p in result:
        page = read_json(read_json(p)["message_pages"][0]["path"])
        assert "visible result" in "".join(page["message_json_fragments"])


def test_diagnostic_aliases_map_only_exact_controller_ids():
    output = {"coverage": {"evidence_refs": ["trial-001"]},
              "findings": [{"evidence_refs": ["trial-001", "trial-001-guessed"]}]}
    normalized = normalize_diagnostic_refs(output, {"trial-001": "ev_exact"})
    assert normalized["coverage"]["evidence_refs"] == ["ev_exact"]
    assert normalized["findings"][0]["evidence_refs"] == ["ev_exact", "trial-001-guessed"]
    assert output["coverage"]["evidence_refs"] == ["trial-001"]


def test_analysis_group_resumes_completed_output_without_new_paid_job(tmp_path, monkeypatch):
    from harnesslens.evolution import analyzer
    from harnesslens.core.budget import CreationBudget
    from harnesslens.core.profiles import HarnessProfile
    monkeypatch.setattr(analyzer, 'power_profile', lambda *args, **kwargs: HarnessProfile('opencode', 'offline/model', 'high', 60))
    candidate = {'id': 'one', 'objective': 'Use a verified result',
        'channel_plan': [{'channel_id': 'instructions_rules', 'operation': 'commit verified result',
                         'experience_ids': ['experience'], 'rationale': 'available at the decision'}],
        'validation': {'trigger': 'result verified', 'out_of_scope': 'value missing',
                       'preservation_check': 'keep missing checks', 'local_behavior_checks': ['commit result']}}
    output = {'coverage': {'experience_ids': ['experience'], 'public_environment_reviewed': True}, 'candidates': [candidate]}
    calls = []
    class Runner:
        def __init__(self, **kwargs): pass
        def run_json(self, **kwargs):
            calls.append(kwargs)
            kwargs['validator'](output)
            return SimpleNamespace(output=output)
    monkeypatch.setattr(analyzer, 'IntelligentHarnessRunner', Runner)
    module = analyzer.AnalyzerModule(run_root=tmp_path, budget=CreationBudget(tmp_path/'budget.json', total=30, baseline_used=0))
    discovery = {'harness_query': {'modifiable_modules': [{'id': 'instructions_rules', 'status': 'modifiable'}]},
                 'task_categories': {}, 'public_environment': {}}
    kwargs = dict(label='baseline-group', side='reusable', experiences=[{'id': 'experience', 'text': 'visible'}], discovery=discovery)
    assert module._run_side(**kwargs) == output
    assert module._run_side(**kwargs) == output
    assert len(calls) == 1
    assert read_json(module.root/'baseline-group_reusable_state.json')['status'] == 'completed'
    with pytest.raises(RuntimeError, match='frozen receipt'):
        module._run_side(**{**kwargs, 'experiences': [{'id': 'experience', 'text': 'changed'}]})


def test_admission_pages_use_original_train_messages_not_only_compact_summary(tmp_path):
    source = write_json(tmp_path/'experience/task.json', {'task_id': 'target', 'trials': [{'evidence_id': 'ref', 'tool_interactions': [{'observed_result': 'clipped'}]}]})
    raw = write_json(tmp_path/'retained.jsonl', {'task_id': 'target', 'scope': 'TRAIN', 'messages': [{'role': 'tool', 'content': 'full original result beyond clipping'}], 'reference_answer': 'MUST NOT COPY'})
    index = {'task_bundle_paths': [str(source)], 'trajectory_paths_by_evidence': {'ref': str(raw)}}
    manifests = admission_evidence(tmp_path, index)
    result = read_json(manifests[0]); assert 'MUST NOT COPY' not in str(result)
    page = read_json(result['message_pages'][0]['path'])
    assert 'full original result beyond clipping' in ''.join(page['message_json_fragments'])
    write_json(raw, {'task_id': 'target', 'scope': 'TEST', 'messages': []})
    with pytest.raises(ValueError, match='frozen TRAIN'):
        admission_evidence(tmp_path, index)


def test_namespaced_tasks_never_overwrite_manifests_and_resume_is_idempotent(tmp_path):
    sources = [str(write_json(tmp_path / 'source' / name / 'shared.json', {
        'task_id': name + '/shared', 'trials': [{'evidence_id': name + '-ref', 'reward': 1}]}))
        for name in ('namespace-a', 'namespace-b')]
    first = admission_evidence(tmp_path, {'task_bundle_paths': sources})
    assert len(set(first)) == 2
    assert [read_json(p)['task_id'] for p in first] == ['namespace-a/shared', 'namespace-b/shared']
    assert admission_evidence(tmp_path, {'task_bundle_paths': sources[::-1]}) == first[::-1]
    assert admission_evidence(tmp_path, {'task_bundle_paths': sources}) == first


def test_frozen_pages_reject_changed_message_without_overwriting_evidence(tmp_path):
    source = write_json(tmp_path / 'source.json', {'task_id': 'task', 'trials': [{'evidence_id': 'ref'}]})
    target = tmp_path / 'evidence' / 'manifest.json'
    paged_bundle(source, destination=target, messages_by_ref={'ref': [{'role': 'tool', 'content': 'original'}]})
    page = read_json(target)['message_pages'][0]['path']; original = read_json(page)
    with pytest.raises(ValueError, match='frozen evidence'):
        paged_bundle(source, destination=target, messages_by_ref={'ref': [{'role': 'tool', 'content': 'changed'}]})
    assert read_json(page) == original
    with pytest.raises(ValueError, match='trial identities'):
        paged_bundle(source, destination=target, messages_by_ref={'unknown': []})
