"""No paid calls: generic source/target mapping through the real Main boundary."""
from pathlib import Path
from types import SimpleNamespace
import copy

import pytest

from harnesslens.core.artifacts import read_json, write_json
from harnesslens.core.budget import CreationBudget
from harnesslens.evolution import main_agent as main
from harnesslens.evolution.candidate_transfer import resolve_transfer, validate_search_disposition


def decision():
    return {'decision': 'materialize_and_rollout', 'selected_candidate_id': 'learned-mechanism',
        'exploration_plan': {'open_problem_ids': ['learned-mechanism'], 'chosen_problem_id': 'learned-mechanism',
            'budget_strategy': 'One bounded source/target comparison', 'turning_point': 'Stop if the required lookup already occurred'},
        'rollout_request': {'task_ids': ['source', 'target', 'canary-a', 'canary-b', 'canary-c'],
            'rationale': 'Exercise the missing normalization and preserve completed lookups',
            'local_success_criteria': ['Observe a supported normalized operand before committing']},
        'admission': {'objective_state': 'supported', 'objective_reason': 'The unnormalized operand caused the recorded failure',
            'trigger_state': 'covered', 'failure_ref': 'target-ref', 'control_state': 'preserved',
            'control_ref': 'source-ref', 'reason': 'Source normalized a raw operand; target committed before normalization'},
        'transfer': {'parent_version': 'v0', 'source_ref': 'source-ref', 'target_ref': 'target-ref',
            'pre_failure_gap': 'Target used a raw operand before normalization',
            'mechanism': 'Apply the learned normalization when this prerequisite is missing',
            'falsifying_observation': 'Target already normalized the operand before committing'}}


@pytest.fixture
def flow(tmp_path, monkeypatch):
    tasks = ['source', 'target', 'canary-a', 'canary-b', 'canary-c']
    evidence = {task: [task + '-ref'] for task in tasks}
    outcomes = {task + '-ref': 'fail' if task == 'target' else 'pass' for task in tasks}
    sources = []
    for task in tasks:
        sources.append(str(write_json(tmp_path / 'bundles' / (task + '.json'), {
            'task_id': task, 'query': 'Normalize and compare the supplied operand',
            'trials': [{'evidence_id': task + '-ref', 'reward': 0 if task == 'target' else 1,
                        'tool_interactions': [{'observed_result': 'raw operand' if task == 'target' else 'normalized operand'}]}]})))
    write_json(tmp_path / 'experience/baseline_source_index.json', {
        'task_ids': tasks, 'evidence_by_task': evidence, 'outcomes': outcomes, 'task_bundle_paths': sources})
    write_json(tmp_path / 'experience/current.json', {'reusable': [
        {'id': 'source-experience', 'text': 'Normalize a raw operand before committing it', 'evidence_refs': ['source-ref']}], 'needs_adjustment': []})
    proposal = {'id': 'learned-mechanism', 'objective': 'Recover a result from an unnormalized operand',
        'objective_type': 'score_recovery', 'recovery_plan': {'success_condition': 'Deliver the supported normalized result',
            'mechanism': 'Normalize before committing', 'verification': 'Inspect operand and delivered result'},
        'channel_plan': [{'channel_id': 'instructions_rules', 'experience_ids': ['source-experience'],
                          'operation': 'Cue missing normalization', 'rationale': 'Visible before committing'}],
        'validation': {'trigger': 'Raw operand lacks required normalization', 'out_of_scope': 'Operand already normalized',
            'preservation_check': 'Keep the normalized result', 'local_behavior_checks': ['Normalization precedes commitment']}}
    write_json(tmp_path / 'analyzer/baseline_reusable.json', {'candidates': [proposal]})
    write_json(tmp_path / 'analyzer/baseline_adjustment.json', {'candidates': []})
    write_json(tmp_path / 'discovery/task_explorer.json', {'categories': [{'task_ids': tasks}]})
    write_json(tmp_path / 'discovery/harness_query.json', {})
    write_json(tmp_path / 'discovery/task_explorer_input.json', {'environment': {}})
    calls, editors = [], []
    holder = {'output': decision()}
    budget = CreationBudget(tmp_path / 'creation_budget.json', total=200, baseline_used=10)
    class Runner:
        def __init__(self, **kwargs): pass
        def run_json(self, *, job_id, input_payload, validator, **kwargs):
            calls.append(input_payload)
            output = copy.deepcopy(holder['output']);validator(output)
            budget.reserve_job(job_id);budget.mark_launched(job_id);budget.settle_job(job_id, outcome='completed')
            return SimpleNamespace(output=output)
    monkeypatch.setattr(main, 'IntelligentHarnessRunner', Runner)
    monkeypatch.setattr(main, 'CellHarnessRepository', lambda **kw: SimpleNamespace(read_candidate_snapshot=lambda version: {'files': []}))
    monkeypatch.setattr(main, 'HarnessEditor', lambda **kw: editors.append(kw) or SimpleNamespace())
    monkeypatch.setattr(main, 'materialize_selected_problem', lambda **kw: ('v1', {}))
    module = main.MainAgentModule(repo_root=Path(__file__).resolve().parents[1], run_root=tmp_path, budget=budget)
    return module, holder, calls, editors, budget


def test_passing_source_maps_to_distinct_failed_target_in_one_main_call_and_resumes(flow):
    module, holder, calls, editors, budget = flow
    result = module.decide_and_materialize()
    assert len(calls) == len(editors) == 1 and budget.status()['created'] == 1
    offered = calls[0]['candidate_portfolio'][0]
    assert offered['transfer_pending'] and offered['evidence_refs'] == ['source-ref']
    assert result.output['candidate']['conversion_task_ids'] == ['target']
    assert result.output['rollout_request']['task_roles']['conversion_tasks'] == ['target']
    assert result.output['rollout_request']['task_roles']['positive_controls'] == ['source']
    assert result.output['candidate']['channel_diffs'][0]['experience_ids'] == ['source-experience']
    assert module.decide_and_materialize().output == result.output
    assert len(calls) == len(editors) == 1
    cached = Path(result.output_path)
    value = read_json(cached);value['transfer']['target_ref'] = 'unseen-test-ref';write_json(cached, value)
    with pytest.raises(ValueError, match='failed TRAIN'):
        module.decide_and_materialize()
    assert len(calls) == 1


@pytest.mark.parametrize('state', ['not_applicable', 'too_late', 'unknown'])
def test_existing_action_late_or_unknown_trigger_never_constructs_editor(flow, state):
    module, holder, calls, editors, budget = flow
    holder['output']['admission']['trigger_state'] = state
    with pytest.raises(main.CandidateMaterializationError):
        module.decide_and_materialize()
    assert len(calls) == 1 and not editors


def test_explicit_no_applicable_mapping_is_cached_without_editor_or_retry(flow):
    module, holder, calls, editors, budget = flow
    holder['output'] = {'decision': 'no_supported_candidate', 'parent_version': 'v0', 'dispositions': [
        {'candidate_id': 'learned-mechanism', 'state': 'not_applicable',
         'reason': 'The failed target already completed the proposed lookup', 'evidence_refs': ['target-ref']}]}
    for _ in range(2):
        with pytest.raises(main.NoSupportedCandidate):
            module.decide_and_materialize()
    assert len(calls) == 1 and not editors and budget.status()['created'] == 1


def test_legacy_retains_the_original_filter_without_new_calls(flow):
    module, holder, calls, editors, budget = flow
    module.options['candidate_transfer_mode'] = 'legacy'
    with pytest.raises(RuntimeError, match='no unattempted'):
        module.decide_and_materialize()
    assert not calls and not editors and budget.status()['created'] == 0


@pytest.mark.parametrize('change', [
    {'source_ref': 'target-ref'}, {'target_ref': 'canary-a-ref'}, {'target_ref': 'TEST-ref'},
    {'parent_version': 'different-parent'}, {'falsifying_observation': ''}])
def test_transfer_identity_and_falsifiability_are_enforced(change):
    output = decision();output['transfer'].update(change)
    with pytest.raises(ValueError):
        resolve_transfer(output, record={'evidence_refs': ['source-ref']},
            evidence_to_task={'source-ref': 'source', 'target-ref': 'target', 'canary-a-ref': 'canary-a'},
            outcomes={'source-ref': 'pass', 'target-ref': 'fail', 'canary-a-ref': 'pass'},
            train_tasks=['source', 'target', 'canary-a'], parent_version='v0')


def test_no_supported_decision_requires_all_candidates_and_real_failure_evidence():
    output = {'decision': 'no_supported_candidate', 'parent_version': 'v0', 'dispositions': [
        {'candidate_id': 'candidate', 'state': 'missing_evidence', 'reason': 'Missing source scope', 'evidence_refs': ['passing']}]}
    with pytest.raises(ValueError, match='failed target'):
        validate_search_disposition(output, available=[{'candidate': {'id': 'candidate'}, 'transfer_pending': True}],
            parent_version='v0', evidence_to_task={'passing': 'source'}, outcomes={'passing': 'pass'})


@pytest.mark.parametrize('field', ['trigger_state', 'control_state'])
def test_cached_transfer_rechecks_trigger_and_control_admission(flow, field):
    module, holder, calls, editors, budget = flow
    result = module.decide_and_materialize();path = Path(result.output_path)
    cached = read_json(path);cached['admission'][field] = 'unknown';write_json(path, cached)
    with pytest.raises(main.CandidateMaterializationError, match='Cached transfer'):
        module.decide_and_materialize()
    assert len(calls) == len(editors) == 1


def test_direct_candidate_cannot_be_deferred_with_unrelated_failure():
    output = {'decision': 'no_supported_candidate', 'parent_version': 'v0', 'dispositions': [
        {'candidate_id': 'direct', 'state': 'not_applicable', 'reason': 'Observed action already completed', 'evidence_refs': ['unrelated']}]}
    kwargs = dict(available=[{'candidate': {'id': 'direct'}, 'evidence_refs': ['own-failure'], 'conversion_task_ids': ['target']}],
        parent_version='v0', evidence_to_task={'own-failure': 'target', 'unrelated': 'other'},
        outcomes={'own-failure': 'fail', 'unrelated': 'fail'})
    with pytest.raises(ValueError, match="candidate's failed target"):
        validate_search_disposition(output, **kwargs)
    output['dispositions'][0]['evidence_refs'] = ['own-failure'];validate_search_disposition(output, **kwargs)


def test_grounded_pool_retains_direct_failure_and_pending_transfer_in_explicit_order():
    direct_failure = {'candidate': {'id': 'failed-direct'}, 'evidence_profile': {'support_tier': 'failure_only'}}
    supported = {'candidate': {'id': 'contrast'}, 'evidence_profile': {'support_tier': 'within_task_contrast'}}
    transfer = {'candidate': {'id': 'transfer'}, 'transfer_pending': True, 'evidence_profile': {'support_tier': 'success_only'}}
    assert main.grounded_portfolio_order([transfer, direct_failure, supported]) == [supported, direct_failure, transfer]


def test_search_dispositions_survive_final_experience_reporting(flow):
    from harnesslens.evolution.controller import IterationController
    module, holder, calls, editors, budget = flow
    holder['output'] = {'decision': 'no_supported_candidate', 'parent_version': 'v0', 'dispositions': [
        {'candidate_id': 'learned-mechanism', 'state': 'not_applicable',
         'reason': 'Target already normalized the operand', 'evidence_refs': ['target-ref']}]}
    with pytest.raises(main.NoSupportedCandidate):
        module.decide_and_materialize()
    write_json(module.run_root / 'analyzer/baseline_experience_dispositions.json', {
        'items': [{'experience_id': 'source-experience', 'candidate_ids': ['learned-mechanism']}]})
    controller = object.__new__(IterationController);controller.run_root = module.run_root
    output = read_json(controller._finalize_dispositions(selected_candidate_ids=set()))
    assert output['items'][0]['search_dispositions'][0]['reason'] == 'Target already normalized the operand'
    assert 'No rollout was run' in output['items'][0]['reason']
    assert output['search_dispositions'][0]['evidence_refs'] == ['target-ref']
