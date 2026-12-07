import copy
from types import SimpleNamespace

import pytest

from harnesslens.core.artifacts import read_json, write_json
from harnesslens.core.budget import CreationBudget
from harnesslens.evolution import diagnostics
from harnesslens.evolution.analyzer import CAUSAL_FIELDS, relevant_post_experiences
from harnesslens.evolution.options import evolution_options
from harnesslens.evolution.evidence_access import delivery_observation, train_trial_bindings
from harnesslens.evolution.analyzer import validate_adjustment_anchors
from harnesslens.evolution.candidate_goal import partition_goal_portfolio


def _candidate():
    return {
        "id": "proposed",
        "objective": "Commit a supported result before optional exploration",
        "objective_type": "score_recovery",
        "recovery_plan": {
            "success_condition": "Deliver the requested supported answer",
            "mechanism": "Commit the established result before optional work can exhaust execution",
            "verification": "Compare the delivered answer and verify the ordering of writes and optional work",
        },
        **{field: "Evidence-supported completion hypothesis" for field in CAUSAL_FIELDS},
        "channel_plan": [
            {
                "channel_id": "instructions_rules",
                "experience_ids": ["failure"],
                "operation": "Checkpoint the supported result",
                "rationale": "Required delivery was omitted",
            }
        ],
        "validation": {
            "trigger": "All requested operands are present but no answer has been committed",
            "out_of_scope": "Required operands are missing",
            "preservation_check": "Continue retrieving missing operands",
            "local_behavior_checks": ["Answer write precedes optional exploration"],
        },
    }


def test_train_citations_bind_task_outcome_and_original_quote(tmp_path):
    paths = {}
    for task, ref, trial, text in (('report', 'failure-ref', 0, 'optional search continued'),
                                   ('control', 'control-ref', 1, 'result committed')):
        paths[ref] = str(write_json(tmp_path/f'{task}.json', {
            'scope': 'TRAIN', 'task_id': task, 'trial': trial,
            'messages': [{'role': 'tool', 'content': text}],
        }))
    index = {'trajectory_paths_by_evidence': paths, 'evidence_by_task': {'report': ['failure-ref'], 'control': ['control-ref']},
             'outcomes': {'failure-ref': 'fail', 'control-ref': 'pass'}}
    trials = train_trial_bindings(index, index['outcomes'])
    citation = {'evidence_ref': 'failure-ref', 'task_id': 'report', 'trial': 0, 'role': 'reference',
                'outcome': 'fail', 'source': 'message', 'sequence': 0, 'quote': 'optional search continued'}
    output = {'status': 'blocked', 'candidate': None, 'coverage': {'evidence_refs': list(trials)},
              'missing_evidence': ['Need a public source for the required definition.'],
              'findings': [{'observation': 'The failed attempt continued searching.', 'evidence_refs': ['failure-ref'],
                            'citations': [citation]}]}
    options = dict(evidence_refs=set(trials), experience_ids=set(), harness_query={}, harness='opencode', trial_bindings=trials)
    diagnostics.validate_diagnosis(output, **options)
    for changes in ({'task_id': 'control', 'trial': 1, 'outcome': 'pass'}, {'quote': 'result committed'}, {'role': 'candidate'}):
        with pytest.raises(ValueError, match='TRAIN citation'):
            changed = copy.deepcopy(output)
            changed['findings'][0]['citations'][0].update(changes)
            diagnostics.validate_diagnosis(changed, **options)

    candidate = _candidate()
    candidate['first_divergence'] = {'citation': citation, 'parent_action': 'Continue optional search',
                                     'alternative_action': 'Commit the available result', 'intervention_before': 'Before optional search'}
    validate_adjustment_anchors({'candidates': [candidate]}, [{'id': 'failure', 'evidence_refs': ['failure-ref']}], trials)
    candidate['first_divergence']['alternative_action'] = ' continue  optional search '
    with pytest.raises(ValueError, match='change what the parent already did'):
        validate_adjustment_anchors({'candidates': [candidate]}, [{'id': 'failure', 'evidence_refs': ['failure-ref']}], trials)


def test_goal_review_is_bounded_and_requires_verified_failure():
    verified = dict(_candidate(), objective_type='behavior_quality', _verified_adjustment_anchor=True,
                    first_divergence={'citation': {'evidence_ref': 'failed-0'}})
    records = [{'side': 'adjustment', 'candidate': {**verified, 'id': str(i)}, 'evidence_refs': ['failed-0']}
               for i in range(3)]
    records[0]['candidate']['_verified_adjustment_anchor'] = False
    eligible, deferred = partition_goal_portfolio(records, failed_refs={'failed-0'})
    assert [(r['candidate']['id'], r['goal_review_failure_ref']) for r in eligible] == [('1', 'failed-0')]
    assert {r['candidate_id'] for r in deferred} == {'0', '2'}
    assert not partition_goal_portfolio(records, failed_refs={'failed-0'}, goal_review_used=True)[0]


def test_delivery_facts_distinguish_missing_wrong_path_and_partial():
    response = {'submission_source': 'response', 'answer': 'Returned in chat.',
                'execution_diagnostic': {'expected_output_artifact': 'output/answer.txt'}}
    assert delivery_observation(response)['state'] == 'not_written'
    write = {'tool': 'write', 'write_confirmed': True, 'sequence': 12, 'arguments': {'filePath': './answer.txt'}}
    assert delivery_observation(response, interactions=[write])['state'] == 'wrong_location'
    assert delivery_observation(response, interactions=[{**write, 'write_confirmed': False}])['state'] == 'not_written'
    artifact = {**response, 'submission_source': 'artifact'}
    assert delivery_observation(artifact)['state'] == 'artifact_present'
    for completeness, expected in ((.5, 'partial'), (1, 'complete')):
        graded = dict(artifact, grader_diagnostic={'score_dimensions': {'COMPLETENESS': completeness}})
        assert delivery_observation(graded)['state'] == expected


@pytest.fixture
def diagnostic_run(tmp_path, monkeypatch):
    refs = {"failure-task": ["failed-0", "failed-1"], "control-task": ["passed-0", "passed-1"]}
    outcomes = {
        ref: "fail" if ref.startswith("failed") else "pass"
        for values in refs.values()
        for ref in values
    }
    paths, evidence_by_path, bundles = {}, {}, []
    for task, evidence_refs in refs.items():
        paths[task] = []
        for ref in evidence_refs:
            path = write_json(
                tmp_path / "retained" / f"{ref}.jsonl",
                {
                    "messages": [{"role": "tool", "content": "visible-data" * 1000}],
                    "expected_answer": "hidden-label-must-stay-out",
                },
            )
            paths[task].append(str(path))
            evidence_by_path[str(path)] = ref
        bundle = write_json(
            tmp_path / "experience" / "baseline_task_bundles" / f"task_{task}.json",
            {
                "task_id": task,
                "query": "Compare the recorded values",
                "trials": [
                    {"evidence_id": ref, "reward": 0 if outcomes[ref] == "fail" else 1}
                    for ref in evidence_refs
                ],
            },
        )
        bundles.append(str(bundle))
    write_json(
        tmp_path / "experience" / "baseline_source_index.json",
        {
            "task_ids": list(refs),
            "task_bundle_paths": bundles,
            "evidence_by_task": refs,
            "outcomes": outcomes,
        },
    )
    write_json(
        tmp_path / "experience" / "current.json",
        {
            "reusable": [],
            "needs_adjustment": [
                {
                    "id": "failure",
                    "text": "No answer was committed",
                    "evidence_refs": refs["failure-task"],
                }
            ],
        },
    )
    write_json(
        tmp_path / "analyzer" / "baseline_adjustment.json",
        {
            "problems": [
                {
                    "id": "unresolved-completion",
                    "candidate_id": "",
                    "priority": 1,
                    "experience_ids": ["failure"],
                    "evidence_refs": refs["failure-task"],
                }
            ]
        },
    )
    write_json(
        tmp_path / "discovery" / "harness_query.json",
        {
            "modifiable_modules": [{"id": "instructions_rules", "status": "modifiable"}],
        },
    )
    write_json(tmp_path / "discovery" / "task_explorer_input.json", {"environment": {}})
    write_json(
        tmp_path / "discovery" / "task_explorer.json", {"categories": [{"task_ids": list(refs)}]}
    )
    monkeypatch.setattr(
        diagnostics.BaselineDataset,
        "from_ingest_event",
        lambda path: SimpleNamespace(
            trajectories_by_task=paths,
            evidence_by_path=evidence_by_path,
        ),
    )
    budget = CreationBudget(tmp_path / "creation_budget.json", total=100, baseline_used=4)
    options = {
        "diagnostic_creation_limit": 2,
        "diagnostic_problem_limit": 1,
        "diagnostic_task_limit": 3,
    }
    calls = []

    class Runner:
        def __init__(self, **kwargs):
            assert kwargs["allowed_builtin_tools"] == ("read",)
            self.workspace = kwargs["workspace_root"]
            self.workspace.mkdir(parents=True, exist_ok=True)

        def run_json(self, *, job_id, input_payload, validator, **kwargs):
            from harnesslens.harnesses.opencode_runtime import _validated_workspace

            _validated_workspace(self.workspace.resolve(), self.workspace / job_id)
            calls.append(input_payload)
            for path in input_payload["task_bundle_paths"]:
                bundle = read_json(path)
                assert "hidden-label-must-stay-out" not in str(bundle)
                pages = [read_json(page["path"]) for page in bundle["message_pages"]]
                assert pages and all(len("".join(page["message_json_fragments"])) <= 12000 for page in pages)
                assert "visible-data" in "".join("".join(page["message_json_fragments"]) for page in pages)
                assert "hidden-label-must-stay-out" not in str(pages)
            output = {
                "status": "ready",
                "coverage": {"evidence_refs": list(outcomes)},
                "findings": [
                    {
                        "observation": "The failed branch omitted a required answer write",
                        "evidence_refs": ["failed-0"],
                    }
                ],
                "missing_evidence": [],
                "candidate": _candidate(),
            }
            validator(output)
            budget.reserve_job(job_id)
            budget.mark_launched(job_id)
            budget.settle_job(job_id, outcome="succeeded")
            return SimpleNamespace(output=output)

    monkeypatch.setattr(diagnostics, "IntelligentHarnessRunner", Runner)
    module = diagnostics.DiagnosticModule(
        run_root=tmp_path, budget=budget, harness="opencode", options=options
    )
    return module, calls


def test_unresolved_problem_becomes_a_valid_candidate_and_resume_reuses_evidence(diagnostic_run):
    from harnesslens.evolution.candidate_goal import partition_goal_portfolio
    from harnesslens.evolution.main_agent import promotion_headroom_portfolio

    module, calls = diagnostic_run
    candidates = module.run(baseline_event="unused", parent_version="v0", rollout_reserve=50)
    assert len(candidates) == len(calls) == 1
    assert candidates[0]["_parent_version"] == "v0"
    assert candidates[0]["_conversion_task_ids"] == ["failure-task"]
    eligible, deferred = partition_goal_portfolio([{
        "candidate": candidates[0], "side": "diagnostic",
        "declared_conversion_task_ids": candidates[0]["_conversion_task_ids"],
    }])
    assert not deferred
    assert promotion_headroom_portfolio(eligible)[0]["conversion_task_ids"] == ["failure-task"]
    assert module.budget.status()["created"] == 1
    resumed = module.run(baseline_event="unused", parent_version="v0", rollout_reserve=50)
    assert resumed == candidates
    assert len(calls) == 1
    assert module.budget.status()["created"] == 1


def test_diagnostic_uses_canonical_run_root_but_rejects_job_symlink(diagnostic_run):
    from harnesslens.harnesses.opencode_runtime import _validated_workspace

    module, calls = diagnostic_run
    alias = module.run_root / "runs-alias"
    alias.symlink_to(module.run_root, target_is_directory=True)
    via_alias = diagnostics.DiagnosticModule(
        run_root=alias, budget=module.budget, harness="opencode", options=module.options,
    )
    assert via_alias.run_root == module.run_root
    assert via_alias.run(baseline_event="unused", parent_version="v0", rollout_reserve=50)
    assert len(calls) == 1
    assert module.run(baseline_event="unused", parent_version="v0", rollout_reserve=50)
    assert len(calls) == 1
    jobs = module.run_root / "intelligent_jobs"
    (jobs / "linked-job").symlink_to(module.run_root / "retained", target_is_directory=True)
    with pytest.raises(ValueError, match="contains a symlink"):
        _validated_workspace(jobs, jobs / "linked-job")


@pytest.mark.parametrize("objective", ["diagnostic", "behavior_quality", None, "incomplete_recovery"])
def test_ready_diagnosis_uses_the_same_objective_gate(objective):
    candidate = _candidate()
    if objective is None:
        candidate.pop("objective_type")
    elif objective == "incomplete_recovery":
        candidate["recovery_plan"].pop("verification")
    else:
        candidate["objective_type"] = objective
    output = {
        "status": "ready", "coverage": {"evidence_refs": ["failed"]},
        "findings": [{"observation": "Required output omitted", "evidence_refs": ["failed"]}],
        "missing_evidence": [], "candidate": candidate,
    }
    kwargs = {
        "evidence_refs": {"failed"}, "experience_ids": {"failure"}, "harness": "opencode",
        "harness_query": {"modifiable_modules": [{"id": "instructions_rules", "status": "modifiable"}]},
    }
    with pytest.raises(ValueError, match="ready diagnosis requires a score_recovery candidate"):
        diagnostics.validate_diagnosis(output, **kwargs)
    if objective != "incomplete_recovery":
        diagnostics.validate_diagnosis(output, **kwargs, require_score_recovery=False)


@pytest.mark.parametrize("repaired", [True, False])
def test_diagnostic_objective_mismatch_gets_one_targeted_repair(diagnostic_run, monkeypatch, repaired):
    import json

    module, _ = diagnostic_run
    calls = []

    class Reviewer:
        def __init__(self, **kwargs):
            pass

        def run_json(self, *, job_id, input_payload, validator, **kwargs):
            calls.append(input_payload)
            assert input_payload["require_score_recovery"] is True
            module.budget.reserve_job(job_id)
            module.budget.mark_launched(job_id)
            refs = list(input_payload["evidence_aliases"].values())
            output = {
                "status": "ready", "coverage": {"evidence_refs": refs},
                "findings": [{"observation": "Required output omitted", "evidence_refs": ["failed-0"]}],
                "missing_evidence": [], "candidate": {**_candidate(), "objective_type": "diagnostic"},
            }
            if len(calls) == 2:
                assert input_payload["repair"]["previous_output"] == output
                assert "ready diagnosis requires a score_recovery candidate" in input_payload["retry_context"]
                if repaired:
                    output.update(status="blocked", candidate=None, missing_evidence=["Evidence that the change restores the result"])
            try:
                validator(output)
            except ValueError as exc:
                path = module.run_root / f"{job_id}.stdout"
                path.write_text(json.dumps(output))
                module.budget.settle_job(job_id, outcome="malformed_output")
                return SimpleNamespace(output=None, outcome="malformed_output", validation_error=str(exc), stdout_path=path)
            module.budget.settle_job(job_id, outcome="succeeded")
            return SimpleNamespace(output=output)

    monkeypatch.setattr(diagnostics, "IntelligentHarnessRunner", Reviewer)
    assert module.run(baseline_event="unused", parent_version="v0", rollout_reserve=50) == []
    queue = read_json(module.root / "queue.json")
    assert queue["problems"][0]["status"] == ("blocked" if repaired else "review_pending")
    assert not queue["candidate_ids"]
    assert module.run(baseline_event="unused", parent_version="v0", rollout_reserve=50) == []
    assert len(calls) == module.budget.status()["created"] == 2


def test_diagnosis_preserves_a_complete_validation_reserve(diagnostic_run):
    module, calls = diagnostic_run
    assert module.run(baseline_event="unused", parent_version="v0", rollout_reserve=96) == []
    assert not calls
    queue = read_json(module.root / "queue.json")
    assert queue["problems"][0]["status"] == "budget_deferred"


def test_oversized_raw_trajectories_do_not_start_a_diagnostic_model(diagnostic_run):
    module, calls = diagnostic_run
    for path in (module.run_root / "retained").glob("failed-*.jsonl"):
        path.write_text("oversized-unparsed" * 600000)
    assert module.run(baseline_event="unused", parent_version="v0", rollout_reserve=50) == []
    assert not calls
    assert read_json(module.root / "queue.json")["problems"][0]["status"] == "input_too_large"


def test_malformed_diagnosis_cannot_use_unknown_evidence_or_skip_an_evidence_gap():
    kwargs = dict(
        evidence_refs={"failure"},
        experience_ids={"failure"},
        harness_query={
            "modifiable_modules": [{"id": "instructions_rules", "status": "modifiable"}]
        },
        harness="opencode",
    )
    blocked = {
        "status": "blocked",
        "coverage": {"evidence_refs": ["failure"]},
        "findings": [
            {"observation": "Selected scope needs a definition", "evidence_refs": ["failure"]}
        ],
        "missing_evidence": ["Metric definition"],
        "candidate": None,
    }
    diagnostics.validate_diagnosis(blocked, **kwargs)
    invalid = copy.deepcopy(blocked)
    invalid["findings"][0]["evidence_refs"] = ["held-out-test"]
    with pytest.raises(ValueError, match="TRAIN evidence"):
        diagnostics.validate_diagnosis(invalid, **kwargs)
    invalid = {**blocked, "status": "ready", "candidate": _candidate()}
    with pytest.raises(ValueError, match="unresolved evidence"):
        diagnostics.validate_diagnosis(invalid, **kwargs)


def test_diagnostic_repair_reports_all_reference_errors_without_rewriting_the_draft():
    output = {"status": "blocked", "coverage": {"evidence_refs": ["failed"]},
              "findings": [{"observation": "A scope remains uncertain", "evidence_refs": [
                  "failed", "runtime:channel:skills"]}],
              "missing_evidence": ["Public definition"], "candidate": None}
    original = copy.deepcopy(output)
    with pytest.raises(ValueError) as caught:
        diagnostics.validate_diagnosis(output, evidence_refs={"failed", "passed"},
            experience_ids=set(), harness_query={}, harness="opencode")
    assert "missing=['passed']" in str(caught.value)
    assert "findings[0]" in str(caught.value) and "runtime:channel:skills" in str(caught.value)
    assert output == original


def test_cached_invalid_diagnostic_is_preserved_for_targeted_repair(diagnostic_run, monkeypatch):
    import json
    module, _ = diagnostic_run
    refs = {"failed-0", "failed-1", "passed-0", "passed-1"}
    invalid = {"status": "blocked", "coverage": {"evidence_refs": ["failed-0"]},
               "findings": [{"observation": "Scope not established", "evidence_refs": [
                   "failed-0", "runtime:channel:skills"]}],
               "missing_evidence": ["Public scope definition"], "candidate": None}
    cached = module.run_root / "intelligent_jobs/diagnostic-repair-retry-02/opencode.stdout"
    cached.parent.mkdir(parents=True);cached.write_text(json.dumps(invalid))
    original = cached.read_bytes()
    valid = copy.deepcopy(invalid)
    valid["coverage"]["evidence_refs"] = sorted(refs)
    valid["findings"][0]["evidence_refs"] = ["failed-0"]
    def validate(output):
        diagnostics.validate_diagnosis(output, evidence_refs=refs,
            experience_ids=set(), harness_query={}, harness="opencode")
    calls = []
    class Repair:
        def __init__(self, **kwargs): pass
        def run_json(self, *, job_id, input_payload, validator, **kwargs):
            calls.append(input_payload)
            assert input_payload["repair"]["previous_output"] == invalid
            assert "missing=" in input_payload["retry_context"]
            assert "runtime:channel:skills" in input_payload["retry_context"]
            validator(valid)
            module.budget.reserve_job(job_id);module.budget.mark_launched(job_id)
            module.budget.settle_job(job_id, outcome="succeeded")
            return SimpleNamespace(output=valid)
    monkeypatch.setattr(diagnostics, "IntelligentHarnessRunner", Repair)
    assert module._diagnose(key="repair", payload={}, validate=validate, reserve=50) == valid
    assert len(calls) == 1 and module.budget.status()["created"] == 1
    assert cached.read_bytes() == original


def test_initial_analysis_reuse_excludes_only_later_diagnostic_code():
    from harnesslens.evolution.controller import _analysis_workflow_files, ANALYSIS_REUSE_WORKFLOW_FILES
    files = {name: name + "-hash" for name in ANALYSIS_REUSE_WORKFLOW_FILES}
    first = {"files": {**files, "harnesslens/evolution/diagnostics.py": "old"}}
    second = {"files": {**files, "harnesslens/evolution/diagnostics.py": "new"}}
    assert _analysis_workflow_files(first, side="source") == _analysis_workflow_files(second, side="target")
    assert "harnesslens/evolution/candidate_goal.py" in files
    assert "harnesslens/evolution/analyzer.py" in files


def test_optional_diagnostic_tool_checks_use_the_existing_normalization():
    candidate = _candidate()
    candidate["validation"]["tool_checks"] = {"target": [{"tool": "write"}]}
    output = {
        "status": "ready",
        "coverage": {"evidence_refs": ["failure"]},
        "findings": [
            {"observation": "Required result was not written", "evidence_refs": ["failure"]}
        ],
        "missing_evidence": [],
        "candidate": candidate,
    }
    diagnostics.validate_diagnosis(
        output,
        evidence_refs={"failure"},
        experience_ids={"failure"},
        harness_query={
            "modifiable_modules": [{"id": "instructions_rules", "status": "modifiable"}]
        },
        harness="opencode",
    )


def test_post_analysis_keeps_all_tested_task_experiences_and_source_hypotheses():
    baseline = {
        "reusable": [{"id": "source", "evidence_refs": ["other-ref"]}],
        "needs_adjustment": [
            {"id": "tested", "evidence_refs": ["tested-ref"]},
            {"id": "unrelated", "evidence_refs": ["other-ref"]},
        ],
    }
    selected = relevant_post_experiences(
        baseline=baseline,
        decision={"candidate": {"channel_diffs": [{"experience_ids": ["source"]}]}},
        baseline_index={"evidence_by_task": {"tested-task": ["tested-ref"]}},
        task_ids=["tested-task"],
    )
    assert selected["reusable"] == baseline["reusable"]
    assert [item["id"] for item in selected["needs_adjustment"]] == ["tested"]


def test_evolution_options_are_frozen_for_resume(tmp_path, monkeypatch):
    options = evolution_options(tmp_path)
    assert options["proposal_parent_mode"] == "independent"
    monkeypatch.setenv("HAI_DIAGNOSTIC_CREATION_LIMIT", "0")
    with pytest.raises(RuntimeError, match="frozen run"):
        evolution_options(tmp_path)


def test_diagnosis_recovers_unassigned_failures_and_prefers_mixed_trials():
    index = {
        "evidence_by_task": {"all-fail": ["f1"], "mixed": ["f2", "p2"]},
        "outcomes": {"f1": "fail", "f2": "fail", "p2": "pass"},
    }
    problems = diagnostics.diagnostic_problems(
        {"problems": [{"id": "missing-refs", "experience_ids": ["assigned"]}]},
        {"f1": "all-fail", "f2": "mixed"},
        index["outcomes"],
        [{"id": "assigned", "evidence_refs": ["f1"]}, {"id": "orphan", "evidence_refs": ["f2"]}],
    )
    assert {problem["id"] for problem in problems} == {"missing-refs", "unassigned-orphan"}
    assert diagnostics.diagnostic_tasks(
        failed_tasks=["all-fail", "mixed"], categories=[], index=index, limit=1
    ) == ["mixed"]


def test_experience_already_used_by_a_candidate_is_not_diagnosed_as_an_orphan():
    assert (
        diagnostics.diagnostic_problems(
            {"problems": [], "candidates": [{"channel_plan": [{"experience_ids": ["covered"]}]}]},
            {"failed": "task"},
            {"failed": "fail"},
            [{"id": "covered", "evidence_refs": ["failed"]}],
        )
        == []
    )


def test_oversized_diagnostic_evidence_is_omitted_whole(tmp_path):
    one = tmp_path / "one.json"
    two = tmp_path / "two.json"
    one.write_text("a" * 800)
    two.write_text("b" * 800)
    selected, omitted = diagnostics.bounded_diagnostic_inputs(
        [str(one), str(two)],
        payload={},
        context_limit=1000 + (len(diagnostics.DIAGNOSIS_SYSTEM.encode()) + 1200) // 2,
        output_limit=1000,
    )
    assert selected + omitted == [str(one), str(two)]
    assert selected == [str(one)]
    assert one.read_text() == "a" * 800


def test_same_basename_diagnostic_targets_remain_distinct(diagnostic_run):
    module, calls = diagnostic_run
    index_path = module.run_root / 'experience/baseline_source_index.json'
    index = read_json(index_path);paths = []
    for number, path in enumerate(index['task_bundle_paths']):
        paths.append(str(write_json(module.run_root / f'namespaced-{number}/shared.json', read_json(path))))
    index['task_bundle_paths'] = paths;write_json(index_path, index)
    assert module.run(baseline_event='unused', parent_version='v0', rollout_reserve=50)
    returned = calls[0]['task_bundle_paths']
    assert len(set(returned)) == 2
    assert {read_json(path)['task_id'] for path in returned} == {'failure-task', 'control-task'}


def test_incremental_diagnoses_share_matching_findings_and_resume_without_new_calls(diagnostic_run):
    module, calls = diagnostic_run
    module.options.update(diagnostic_strategy='incremental', diagnostic_max_steps=8, diagnostic_token_limit=1000000, diagnostic_problem_limit=2)
    path = module.run_root / 'analyzer/baseline_adjustment.json';adjustment = read_json(path)
    adjustment['problems'].append({**adjustment['problems'][0], 'id': 'different-hypothesis'})
    write_json(path, adjustment)
    result = module.run(baseline_event='unused', parent_version='v0', rollout_reserve=50)
    assert len(calls) == 2 and len(result) == 2
    assert not calls[0]['prior_reviews'] and calls[1]['prior_reviews']
    assert calls[1]['prior_reviews'][0]['findings'][0]['evidence_refs'] == ['failed-0']
    assert module.run(baseline_event='unused', parent_version='v0', rollout_reserve=50) == result
    assert len(calls) == 2


def test_observed_token_threshold_stops_new_diagnosis_but_valid_cache_still_reuses(diagnostic_run):
    module, calls = diagnostic_run
    module.options.update(diagnostic_strategy='incremental', diagnostic_max_steps=8, diagnostic_token_limit=50)
    module.budget.reserve_job('diagnostic-already-paid');module.budget.mark_launched('diagnostic-already-paid')
    module.budget.settle('diagnostic-already-paid', outcome='completed', usage={'total': 50}, usage_complete=True)
    assert not module.run(baseline_event='unused', parent_version='v0', rollout_reserve=50)
    assert not calls
    assert read_json(module.root / 'queue.json')['problems'][0]['status'] == 'budget_deferred'


def test_valid_diagnostic_stdout_is_reused_even_after_token_allowance(diagnostic_run):
    module, calls = diagnostic_run
    module.options.update(diagnostic_strategy='incremental', diagnostic_token_limit=1)
    valid = {'status': 'blocked', 'coverage': {'evidence_refs': ['trial']},
             'findings': [{'observation': 'Public definition unavailable', 'evidence_refs': ['trial']}],
             'missing_evidence': ['Public definition'], 'candidate': None}
    stdout = module.run_root / 'intelligent_jobs/diagnostic-cached/opencode.stdout'
    write_json(stdout, valid)
    module.budget.reserve_job('diagnostic-paid');module.budget.mark_launched('diagnostic-paid')
    module.budget.settle('diagnostic-paid', outcome='completed', usage={'total': 50}, usage_complete=True)
    assert module._diagnose(key='cached', payload={}, validate=lambda output: None, reserve=50) == valid
    assert not calls


def test_related_review_is_not_reused_for_changed_parent_or_evidence(tmp_path):
    write_json(tmp_path / 'diagnosis.json', {'parent_version': 'v0', 'problem_id': 'previous',
        'evidence_fingerprints': {'ref': 'same'}, 'result': {'status': 'blocked',
        'findings': [{'observation': 'Retained decision', 'evidence_refs': ['ref']}], 'missing_evidence': ['Definition']}})
    assert diagnostics.prior_diagnostic_context(tmp_path, 'v0', {'ref': 'same'})
    assert not diagnostics.prior_diagnostic_context(tmp_path, 'different', {'ref': 'same'})
    assert not diagnostics.prior_diagnostic_context(tmp_path, 'v0', {'ref': 'changed'})
    assert not diagnostics.prior_diagnostic_context(tmp_path, 'v0', {'ref': 'same'}, max_bytes=1)


@pytest.mark.parametrize('name,value', [('HAI_CANDIDATE_TRANSFER_MODE', 'legacy'), ('HAI_DIAGNOSTIC_STRATEGY', 'legacy'),
    ('HAI_DIAGNOSTIC_MAX_STEPS', '7'), ('HAI_DIAGNOSTIC_TOKEN_LIMIT', '1234')])
def test_new_transfer_and_diagnostic_policies_are_frozen(tmp_path, monkeypatch, name, value):
    evolution_options(tmp_path);monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match='frozen'):
        evolution_options(tmp_path)


def test_incremental_diagnosis_reaches_final_dispositions_with_context_records(diagnostic_run):
    from harnesslens.evolution.controller import IterationController
    module, calls = diagnostic_run
    module.options['diagnostic_strategy'] = 'incremental'
    candidates = module.run(baseline_event='unused', parent_version='v0', rollout_reserve=50)
    assert list((module.root / 'context').glob('*.json'))
    # A retained context from an earlier draft must not be parsed as a diagnosis either.
    write_json(module.root / 'legacy-context.json', [])
    write_json(module.run_root / 'analyzer/baseline_experience_dispositions.json', {
        'items': [{'experience_id': 'failure', 'candidate_ids': []}]})
    controller = object.__new__(IterationController);controller.run_root = module.run_root
    output = read_json(controller._finalize_dispositions(selected_candidate_ids=set(), diagnostic_candidates=candidates))
    assert output['items'][0]['diagnosis']['status'] == 'ready'
    assert output['items'][0]['status'] == 'deferred'
    assert len(calls) == 1
