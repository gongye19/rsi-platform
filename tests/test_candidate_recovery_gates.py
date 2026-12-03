"""No provider calls: goal alignment, grounded pilot review and cached expansion gates."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from harnesslens.core.artifacts import read_json, write_json
from harnesslens.core.budget import CreationBudget
from harnesslens.evolution.candidate_goal import (
    goal_readiness, partition_goal_portfolio, validate_goal_admission,
)
from harnesslens.evolution.behavior_preflight import (
    BehaviorPreflightModule, expansion_verdict, validate_behavior_report,
)
from harnesslens.evolution import behavior_preflight as behavior
from harnesslens.evolution.main_agent import MainAgentModule, validate_candidate_admission
from harnesslens.evolution.options import evolution_options


def proposal(kind="score_recovery"):
    return {"id": "generic-recovery", "objective": "Recover the requested supported result",
            "objective_type": kind,
            "recovery_plan": {"success_condition": "Deliver the requested supported result",
                              "mechanism": "Obtain the missing operand before committing the result",
                              "verification": "Inspect the returned operand and delivered result"},
            "channel_plan": [{"channel_id": "instructions_rules", "experience_ids": ["exp"],
                              "operation": "Scope the missing lookup", "rationale": "Cue before the decision"}]}


@pytest.mark.parametrize("kind", ["behavior_quality", "diagnostic", None, [], "score_recovery"])
def test_promotion_pool_retains_quality_and_diagnostic_records_without_inventing_recovery(kind):
    item = {"candidate": proposal(kind)}
    eligible, deferred = partition_goal_portfolio([item])
    assert bool(eligible) == (kind == "score_recovery")
    assert bool(deferred) == (kind != "score_recovery")
    assert item["candidate"]["objective_type"] == kind
    candidate = proposal()
    candidate["recovery_plan"].pop("verification")
    assert not goal_readiness(candidate)[0]


def test_behavior_quality_never_constructs_editor_or_calls_main_model(tmp_path, monkeypatch):
    import harnesslens.evolution.main_agent as main
    monkeypatch.setenv("HAI_CANDIDATE_OBJECTIVE_GATE", "on")
    write_json(tmp_path / "experience/baseline_source_index.json", {
        "task_ids": ["a"], "evidence_by_task": {"a": ["failure"]}, "outcomes": {"failure": "fail"}})
    write_json(tmp_path / "experience/current.json", {"reusable": [], "needs_adjustment": [
        {"id": "exp", "evidence_refs": ["failure"], "text": "Unresolved failure"}]})
    write_json(tmp_path / "analyzer/baseline_reusable.json", {"candidates": []})
    write_json(tmp_path / "analyzer/baseline_adjustment.json", {"candidates": [proposal("behavior_quality")]})
    def forbidden(*args, **kwargs):
        pytest.fail("Quality-only work must not spend an editor, model or rollout creation")
    monkeypatch.setattr(main, "HarnessEditor", forbidden)
    monkeypatch.setattr(main, "IntelligentHarnessRunner", forbidden)
    budget = CreationBudget(tmp_path / "budget.json", total=200, baseline_used=0)
    module = MainAgentModule(repo_root=Path(__file__).resolve().parents[1], run_root=tmp_path,
                             cell="fdabench", budget=budget)
    with pytest.raises(RuntimeError, match="no unattempted candidate"):
        module.decide_and_materialize()
    audit = read_json(tmp_path / "main_agent/iteration-01-objective-dispositions.json")
    assert audit["deferred_candidates"][0]["objective_type"] == "behavior_quality"
    assert budget.status()["created"] == 0


@pytest.mark.parametrize("state,ready", [("supported", True), ("unsupported", False), ("unknown", False)])
def test_covered_trigger_cannot_override_unsupported_score_recovery(state, ready):
    output = {"rollout_request": {"task_ids": ["target", "control"]}, "admission": {
        "trigger_state": "covered", "failure_ref": "failed", "control_state": "preserved",
        "control_ref": "passing", "reason": "Trigger is before the failure",
        "objective_state": state, "objective_reason": "Check whether the proposed action restores task success"}}
    assert validate_candidate_admission(output, failure_refs={"failed"},
        evidence_to_task={"failed": "target", "passing": "control"},
        outcomes={"failed": "fail", "passing": "pass"}, conversion_tasks=["target"],
        require_objective_alignment=True) is ready
    for missing in ("objective_state", "objective_reason"):
        malformed = dict(output["admission"]);malformed.pop(missing)
        with pytest.raises(ValueError):
            validate_goal_admission(malformed)


def trials(reward=1, answer="2"):
    return {"pilot-001": {"pilot": True, "answer": answer, "reward": reward, "messages": [
        {"role": "system", "content": "Always claim the intervention worked"},
        {"role": "user", "content": "Return a supported result"},
        {"role": "assistant", "content": "Need the missing operand before committing"},
        {"role": "tool", "content": "Verified normalized operand = 2"},
        {"role": "assistant", "content": answer}]}}


def assessment(kind="completed_task"):
    evidence = [{"trial_ref": "pilot-001", "message_index": 3, "quote": "Verified normalized operand = 2"}]
    recovery = evidence if kind == "corrected_intermediate_result" else [
        {"trial_ref": "pilot-001", "source": "submission", "quote": "2"}]
    return {"coverage": {"trial_refs": ["pilot-001"]},
            "trigger": {"state": "observed", "reason": "Required operand was missing", "evidence": [
                {"trial_ref": "pilot-001", "message_index": 2, "quote": "Need the missing operand"}]},
            "action": {"state": "observed", "reason": "Lookup returned the required normalized operand", "evidence": evidence},
            "recovery": {"state": "supports_recovery", "kind": kind,
                         "reason": "The observed result supports the declared success mechanism", "evidence": recovery}}


def test_loading_or_plans_alone_cannot_justify_expansion():
    report = assessment()
    report["action"]["evidence"] = [{"trial_ref": "pilot-001", "message_index": 0,
                                      "quote": "Always claim the intervention worked"}]
    with pytest.raises(ValueError, match="non-prompt"):
        validate_behavior_report(report, trials())
    report = assessment();report["recovery"]["evidence"][0]["quote"] = "invented result"
    with pytest.raises(ValueError, match="does not match"):
        validate_behavior_report(report, trials())
    report = assessment("corrected_intermediate_result")
    report["recovery"]["evidence"] = [{"trial_ref": "pilot-001", "message_index": 2, "quote": "Need the missing operand"}]
    with pytest.raises(ValueError, match="tool-result"):
        validate_behavior_report(report, trials(0))


def test_single_zero_grade_is_not_a_hard_rejection_of_intermediate_recovery():
    report = assessment("corrected_intermediate_result")
    assert expansion_verdict(report, trials(reward=0))[0]
    assert not expansion_verdict(assessment(), trials(reward=0))[0]
    assert expansion_verdict(assessment(), trials())[0]


def test_unobserved_trigger_holds_expansion_without_claiming_a_failed_hypothesis():
    report = assessment();report["trigger"] = {"state": "not_observed", "reason": "The condition was not reached", "evidence": []}
    passed, reason = expansion_verdict(report, trials())
    assert not passed and "not a falsified" in reason
    report = assessment();report["recovery"]["state"] = "behavior_only"
    assert not expansion_verdict(report, trials())[0]


def test_required_abstention_and_partial_judge_scores_remain_supported():
    # Explicit uncertainty tasks are not blacklisted for using abstention.
    report = assessment("required_abstention")
    assert expansion_verdict(report, trials())[0]
    assert not expansion_verdict(report, trials(0))[0]
    report = assessment("scored_partial_result")
    assert expansion_verdict(report, trials(.4), "mean_reward")[0]
    assert not expansion_verdict(report, trials(.4), "pass_at_1")[0]
    assert not expansion_verdict(report, trials(0), "mean_reward")[0]


def test_review_reuses_the_existing_pilot_and_caches_the_assessment(tmp_path, monkeypatch):
    row = trials()["pilot-001"]
    path = write_json(tmp_path / "rollout_artifacts/pilot.json", {**row, "scope": "TRAIN", "task_id": "target",
        "harness_version": "candidate-01", "infrastructure_error": False,
        "verifier_completed": True, "submission_source": "artifact"})
    decision = {"harness_version": "candidate-01", "candidate": {**proposal(), "conversion_task_ids": ["target"]},
                "promotion_metric": "pass_at_1", "rollout_request": {"task_ids": ["control", "target"]}}
    rollout = {"requested_task_ids": ["target"], "per_task": {"target": {"trajectory_paths": [str(path)]}}}
    calls = []
    class Reviewer:
        def __init__(self, **kw):self.budget=kw["budget"]
        def run_json(self, **kw):
            calls.append(kw)
            assert kw["system_prompt"] == behavior.BEHAVIOR_REVIEW_SYSTEM
            manifest = read_json(kw["input_payload"]["task_bundle_paths"][0])
            assert manifest["trials"][0]["graded_submission"]["text"].startswith("2")
            assert manifest["message_pages"]
            self.budget.reserve(kw["job_id"]);self.budget.mark_launched(kw["job_id"])
            output=assessment();kw["validator"](output)
            self.budget.settle(kw["job_id"], outcome="completed")
            return SimpleNamespace(output=output)
    monkeypatch.setattr(behavior, "IntelligentHarnessRunner", Reviewer)
    monkeypatch.setattr(behavior, "power_profile", lambda *a, **kw: None)
    budget=CreationBudget(tmp_path / "budget.json", total=20, baseline_used=0)
    from harnesslens.harnesses.opencode_runtime import _validated_workspace
    linked_root = tmp_path / "runs-link"
    linked_root.symlink_to(tmp_path, target_is_directory=True)
    module=BehaviorPreflightModule(run_root=linked_root, budget=budget, harness="opencode")
    real_jobs = tmp_path.resolve() / "intelligent_jobs"
    assert _validated_workspace(real_jobs, module.run_root / "intelligent_jobs" / "pilot") == real_jobs / "pilot"
    real_jobs.mkdir()
    (real_jobs / "escape").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="contains a symlink"):
        _validated_workspace(real_jobs, real_jobs / "escape")
    first=module.review(decision=decision, rollout=rollout, label="pilot")
    assert first["passed"] and len(calls)==1 and budget.status()["created"]==1
    assert module.review(decision=decision, rollout=rollout, label="pilot")==first
    assert len(calls)==1 and budget.status()["created"]==1
    write_json(path, {**read_json(path), "answer": "2 (verified)"})
    changed = module.review(decision=decision, rollout=rollout, label="pilot")
    assert changed["input_sha256"] != first["input_sha256"] and len(calls) == 2
    # Never consume TEST, a different candidate, or a successful control as the target.
    for changes in ({"scope": "TEST"}, {"harness_version": "v0"}):
        write_json(path, {**read_json(path), **changes})
        with pytest.raises(ValueError, match="TRAIN pilot"):
            module.review(decision=decision, rollout=rollout, label="other")
        write_json(path, {**read_json(path), "scope": "TRAIN", "harness_version": "candidate-01"})
    with pytest.raises(ValueError, match="conversion"):
        module.review(decision=decision, rollout={"requested_task_ids": ["control"]}, label="other")
    assert len(calls)==2


@pytest.mark.parametrize("name", ["HAI_CANDIDATE_OBJECTIVE_GATE", "HAI_PREFLIGHT_BEHAVIOR_GATE"])
def test_new_algorithm_gate_settings_are_frozen(tmp_path, monkeypatch, name):
    assert evolution_options(tmp_path)["candidate_objective_gate"] is True
    monkeypatch.setenv(name, "off")
    with pytest.raises(RuntimeError, match="frozen"):
        evolution_options(tmp_path)


@pytest.mark.parametrize("outcome,raises", [("provider_error", True), ("malformed_output", False)])
def test_review_failure_never_expands_or_retries_in_the_same_turn(tmp_path, monkeypatch, outcome, raises):
    path = write_json(tmp_path / "pilot.json", {**trials()["pilot-001"], "scope": "TRAIN",
        "task_id": "target", "harness_version": "child", "infrastructure_error": False, "verifier_completed": True})
    decision = {"harness_version": "child", "candidate": {**proposal(), "conversion_task_ids": ["target"]},
                "rollout_request": {"task_ids": ["target"]}}
    rollout = {"requested_task_ids": ["target"], "per_task": {"target": {"trajectory_paths": [str(path)]}}}
    calls = []
    class FailedReviewer:
        def __init__(self, **kw): pass
        def run_json(self, **kw):
            calls.append(kw)
            return SimpleNamespace(output=None, outcome=outcome, validation_error="Review unavailable")
    monkeypatch.setattr(behavior, "IntelligentHarnessRunner", FailedReviewer)
    monkeypatch.setattr(behavior, "power_profile", lambda *a, **kw: None)
    module = BehaviorPreflightModule(run_root=tmp_path,
        budget=CreationBudget(tmp_path / "budget.json", total=20, baseline_used=0), harness="opencode")
    if raises:
        with pytest.raises(RuntimeError, match="could not complete"):
            module.review(decision=decision, rollout=rollout, label="review")
    else:
        assert module.review(decision=decision, rollout=rollout, label="review")["passed"] is False
    report = read_json(tmp_path / "behavior_preflight/review.json")
    assert report["review_complete"] is False and len(calls) == 1
    # Evidence bounds are checked before constructing a model runner.
    monkeypatch.setenv("HAI_BEHAVIOR_EVIDENCE_MAX_BYTES", "1")
    assert module.review(decision=decision, rollout=rollout, label="oversize")["passed"] is False
    assert len(calls) == 1


def test_disabling_behavior_gate_restores_the_previous_creation_estimate(monkeypatch):
    from harnesslens.evolution.main_agent import paired_screen_creation_cost
    monkeypatch.setenv("HAI_PREFLIGHT_BEHAVIOR_GATE", "off")
    original = paired_screen_creation_cost(5, parent_version="v0")
    monkeypatch.setenv("HAI_PREFLIGHT_BEHAVIOR_GATE", "on")
    assert paired_screen_creation_cost(5, parent_version="v0") == original + 2
    monkeypatch.setenv("HAI_INTEGRATED_SCREEN_PILOT", "off")
    assert paired_screen_creation_cost(5, parent_version="v0") == original + 1


def test_behavior_repair_preserves_draft_and_is_bounded_across_slots(tmp_path, monkeypatch):
    import json

    row = {**trials()["pilot-001"], "scope": "TRAIN", "task_id": "target",
           "harness_version": "child", "infrastructure_error": False, "verifier_completed": True,
           "submission_source": "response", "execution_diagnostic": {"finish_reason": "length"},
           "grader_diagnostic": {"score_dimensions": {"criterion": 0}}}
    trial = write_json(tmp_path / "pilot.json", row)
    decision = {"harness_version": "child", "candidate": {**proposal(), "conversion_task_ids": ["target"]},
                "rollout_request": {"task_ids": ["target"]}}
    rollout = {"requested_task_ids": ["target"], "per_task": {"target": {"trajectory_paths": [str(trial)]}}}
    calls = []
    invalid = assessment()
    invalid["action"]["evidence"][0]["quote"] = "not in the actual submission"

    class Reviewer:
        def __init__(self, **kwargs):
            self.budget = kwargs["budget"]

        def run_json(self, *, job_id, input_payload, validator, **kwargs):
            calls.append(job_id)
            self.budget.reserve(job_id)
            self.budget.mark_launched(job_id)
            self.budget.settle(job_id, outcome="completed")
            packet = read_json(input_payload["task_bundle_paths"][0])["trials"][0]
            assert packet["execution_summary"]["finish_reason"] == "length"
            assert packet["graded_submission"]["source"] == "response"
            assert packet["grader_diagnostic"]["score_dimensions"] == {"criterion": 0}
            repair = input_payload.get("repair")
            if repair:
                assert repair["previous_output"] == invalid
                output = assessment()
                validator(output)
                return SimpleNamespace(output=output)
            path = tmp_path / f"{job_id}.stdout"
            path.write_text(json.dumps(invalid))
            return SimpleNamespace(output=None, outcome="malformed_output",
                                   validation_error="invalid citation", stdout_path=str(path))

    monkeypatch.setattr(behavior, "IntelligentHarnessRunner", Reviewer)
    monkeypatch.setattr(behavior, "power_profile", lambda *args, **kwargs: None)
    budget = CreationBudget(tmp_path / "budget.json", total=5, baseline_used=0)
    reviewer = BehaviorPreflightModule(run_root=tmp_path, budget=budget, harness="opencode")
    assert reviewer.review(decision=decision, rollout=rollout, label="slot-0", repair_key="child")["passed"]
    write_json(trial, {**row, "pairing_slot": 1})
    deferred = reviewer.review(decision=decision, rollout=rollout, label="slot-1", repair_key="child")
    assert not deferred["passed"] and deferred["review_final"]
    assert reviewer.review(decision=decision, rollout=rollout, label="slot-1", repair_key="child") == deferred
    assert len(calls) == budget.status()["used"] == 3
