from types import SimpleNamespace
import importlib
import json

import pytest

from harnesslens.evolution.controller import (
    ANALYSIS_REUSE_WORKFLOW_FILES,
    _evaluation_requires_confirmation,
    _paired_rollout_outputs_exist,
    TOTAL_CREATION_BUDGET,
    _can_finalize_frozen_run,
    advance_cumulative_version,
    assert_candidate_extends_champion,
    assert_confirmed_promotion,
    confirmation_creation_cost,
    defer_residual_candidate,
    initialize_champion,
    minimum_residual_start_creations,
    minimum_screen_start_creations,
    prepare_analysis_reuse,
    reference_metrics_from_comparison_index,
    reject_unconfirmed_candidate,
    replan_candidate_from_review,
    revision_candidate_from_review,
    select_confirmation_task_ids,
)
from harnesslens.evolution.main_agent import MIN_CANDIDATE_ITERATION_CREATIONS


def _perfect_baseline_fixture(tmp_path):
    artifacts = []
    for trial in range(2):
        path = tmp_path / f"trial-{trial}.jsonl"
        path.write_text(json.dumps({"task_id": "a", "scope": "TRAIN", "trial": trial,
                                    "reward": 1.0, "verifier_completed": True,
                                    "infrastructure_error": False}) + "\n")
        artifacts.append({"path": str(path), "evidence_id": f"e{trial}"})
    event = tmp_path / "baseline.json"
    event.write_text(json.dumps({"baseline_fingerprint": {"task_ids": ["a"]},
                                 "metrics": {"pass_at_2": 1.0},
                                 "agent_workspace_entry": {"trajectory_artifacts": artifacts}}))
    return event


@pytest.mark.parametrize("change", [None, {"reward": 0}, {"reward": .99999},
                                    {"reward": True}, {"infrastructure_error": True},
                                    {"verifier_completed": False}, {"scope": "TEST"},
                                    {"trial": 0}])
def test_perfect_baseline_requires_all_independent_verified_train_trials(tmp_path, monkeypatch, change):
    from harnesslens.evolution import controller
    from harnesslens.benchmarks import task_data
    monkeypatch.setattr(controller, "TRAIN_ROLLOUT_REPEATS", 2)
    monkeypatch.setattr(task_data, "TRAIN_ROLLOUT_REPEATS", 2)
    event = _perfect_baseline_fixture(tmp_path)
    if change:
        path = tmp_path / "trial-1.jsonl"
        path.write_text(json.dumps({**json.loads(path.read_text()), **change}))
    assert controller.baseline_has_no_accuracy_headroom(event, ["a"]) is (change is None)
    assert not controller.baseline_has_no_accuracy_headroom(event, ["different-task"])


@pytest.mark.parametrize("authority", ["authoritative", "behavioral"])
def test_perfect_baseline_finalizes_before_any_paid_analysis(tmp_path, monkeypatch, authority):
    from harnesslens.evolution import controller
    from harnesslens.benchmarks import task_data
    from harnesslens.core.budget import CreationBudget
    monkeypatch.setattr(controller, "TRAIN_ROLLOUT_REPEATS", 2)
    monkeypatch.setattr(task_data, "TRAIN_ROLLOUT_REPEATS", 2)
    event = _perfect_baseline_fixture(tmp_path)
    monkeypatch.setattr(controller, "establish_workflow_fingerprint", lambda **kw: {"sha256": "frozen"})
    monkeypatch.setattr(controller, "evolution_options", lambda *a: {})
    monkeypatch.setattr(controller, "ensure_baseline_event", lambda **kw: event)
    def forbidden(*args, **kwargs):
        pytest.fail("perfect baseline must not launch discovery, experience, analyzer or diagnosis")
    for name in ("DiscoveryModule", "ExperienceModule", "AnalyzerModule", "DiagnosticModule"):
        monkeypatch.setattr(controller, name, forbidden)
    published = []
    def publish(**kw):
        published.append(kw)
        return SimpleNamespace(output_path=str(tmp_path / "final.json"))
    monkeypatch.setattr(controller, "MainAgentModule", lambda **kw: SimpleNamespace(publish_selected=publish))
    instance = controller.IterationController.__new__(controller.IterationController)
    instance.repo_root = instance.run_root = tmp_path
    instance.harness = "opencode"
    instance.initial_harness = None
    instance.incumbent_submissions = ()
    instance.config = SimpleNamespace(cell="dataclaw", train_task_ids=("a",), outcome_authority=authority)
    instance.promotion_metric = "pass_at_1"
    instance.budget = CreationBudget(tmp_path / "budget.json", total=200, baseline_used=2)
    instance._assert_workflow_source = lambda *a: None
    result = instance._run_locked()
    assert result.selected_version == "v0"
    assert result.budget["created"] == 0
    assert published[0]["iteration_history"] == []
    state = json.loads((tmp_path / "controller_state.json").read_text())
    assert state["stage"] == "finalized"
    assert state["details"]["stop_reason"] == "perfect_train_baseline"


def test_iteration_budget_includes_selection_rollout_comparison_and_review():
    assert MIN_CANDIDATE_ITERATION_CREATIONS == 22
    assert TOTAL_CREATION_BUDGET == 200


def test_budget_plan_reserves_the_champion_comparison_before_materializing_a_sibling():
    from harnesslens.evolution.main_agent import build_rollout_budget_plan
    kwargs = dict(parent_version="v0", unattempted_batch_count=2, max_task_count=30,
                  require_selection_comparison=True, selection_task_reserve=1)
    assert build_rollout_budget_plan(remaining_creations=80, **kwargs)["mode"] == "stop"
    assert build_rollout_budget_plan(remaining_creations=81, **kwargs)["mode"] == "stop"
    assert build_rollout_budget_plan(remaining_creations=82, **kwargs)["mode"] == "stop"
    plan = build_rollout_budget_plan(remaining_creations=83, **kwargs)
    assert plan["mode"] == "standard"
    assert plan["selection_comparison_creation_reserve"] == 31


def test_rejected_sibling_preserves_the_current_winner_and_final_lineage():
    from harnesslens.evolution.controller import select_iteration_winner, selected_version_lineage

    review = SimpleNamespace(harness_version="v0", output={"decision": "reject_delta"})
    assert select_iteration_winner(champion="A", proposal_parent="v0", candidate="B", review=review) == ("A", False)
    history = [
        {"candidate_version": "A", "parent_version": "v0"},
        {"candidate_version": "B", "parent_version": "v0"},
    ]
    assert selected_version_lineage("B", history) == {"v0", "B"}


def test_unfunded_sibling_cannot_replace_a_verified_winner(tmp_path):
    from harnesslens.evolution.controller import defer_sibling_selection, select_iteration_winner, sibling_comparison_tasks

    review = SimpleNamespace(harness_version="B", output={"decision": "accept_delta", "selected_version": "B"}, output_path="original-review.json")
    deferred = defer_sibling_selection(parent_review=review, champion="A", output_path=tmp_path / "pending.json")
    assert deferred.output["decision"] == "review_pending"
    assert select_iteration_winner(champion="A", proposal_parent="v0", candidate="B", review=deferred) == ("A", False)
    tasks = sibling_comparison_tasks(
        candidate_tasks=["target", "control"], champion="A", history=[
            {"candidate_version": "A", "parent_version": "v0", "review_evidence": {"recovered_task_ids": ["prior-gain"]}},
            {"candidate_version": "rejected", "parent_version": "v0", "review_evidence": {"recovered_task_ids": ["unrelated"]}},
        ],
    )
    assert tasks == ("target", "control", "prior-gain")


def test_sibling_switch_exposes_removed_reference_changes():
    from harnesslens.evolution.controller import reference_comparison_decision
    result = reference_comparison_decision(
        decision={"candidate": {"parent_version": "v0", "channel_diffs": [{"channel_id": "instructions_rules", "experience_ids": ["B"]}]}},
        reference_version="A", reference_workspace={"files": [{"scope": "project", "path": "AGENTS.md", "content": "A rule"}]},
        candidate_workspace={"files": [{"scope": "project", "path": "AGENTS.md", "content": "B rule"}]},
        reference_history=[{"candidate_version": "A", "channel_diffs": [{"channel_id": "skills", "experience_ids": ["A"]}]}],
    )
    candidate = result["candidate"]
    assert candidate["parent_version"] == "v0"
    assert candidate["reference_version"] == "A"
    assert {plan["channel_id"] for plan in candidate["channel_diffs"]} == {"instructions_rules", "skills"}
    assert candidate["comparison_file_contents"][0]["reference"] == "A rule"
    assert candidate["comparison_file_contents"][0]["candidate"] == "B rule"


def test_champion_protection_keeps_its_original_confirmed_gains_after_a_switch():
    from harnesslens.evolution.controller import sibling_comparison_tasks
    tasks = sibling_comparison_tasks(candidate_tasks=["C-target"], champion="B", history=[
        {"candidate_version": "A", "parent_version": "v0", "review_evidence": {"recovered_task_ids": ["A-gain"]}},
        {"candidate_version": "B", "parent_version": "v0",
         "review_evidence": {"recovered_task_ids": ["B-vs-A"]},
         "parent_review_evidence": {"recovered_task_ids": ["B-vs-v0"]}},
    ])
    assert set(tasks) == {"C-target", "B-vs-A", "B-vs-v0"}


def test_sibling_comparison_includes_native_tool_description_changes():
    from harnesslens.evolution.controller import reference_comparison_decision
    manifest = {"tool_desc_patches": {"lookup": {"desc": "Require scoped values"}}}
    result = reference_comparison_decision(
        decision={"candidate": {"parent_version": "v0", "channel_diffs": []}}, reference_version="A",
        reference_workspace={"files": []}, candidate_workspace={"files": []},
        reference_manifest=manifest, candidate_manifest={},
        reference_history=[{"candidate_version": "A", "manifest_delta": manifest}],
    )
    assert result["candidate"]["comparison_manifest_diff"]["reference"] == manifest
    assert result["candidate"]["reference_removed_changes"][0]["manifest_delta"] == manifest


@pytest.mark.parametrize("metric,rewards", [("pass_at_1", [0, 1]), ("mean_reward", [.4, .5])])
def test_sibling_cannot_drop_an_observed_champion_gain_even_without_attribution(tmp_path, metric, rewards):
    from harnesslens.evolution.controller import preserve_champion_gains
    from harnesslens.evolution.rollout import PairedRolloutResult
    review = SimpleNamespace(harness_version="B", output={"decision": "accept_delta", "selected_version": "B"})
    pair = PairedRolloutResult(
        candidate=SimpleNamespace(output={"per_task": {"protected": {"rewards": rewards}}}),
        parent=SimpleNamespace(output={"per_task": {"protected": {"rewards": [1, 1]}}}),
    )
    result = preserve_champion_gains(review=review, pair=pair, protected_tasks=["protected"], champion="A",
                                     output_path=tmp_path / "guard.json", promotion_metric=metric)
    assert result.harness_version == "A"
    assert result.output["decision"] == "reject_delta"
    assert result.output["champion_preservation"]["regressed_task_ids"] == ["protected"]


def test_total_creation_budget_can_be_overridden(monkeypatch):
    import harnesslens.evolution.controller as controller_module

    monkeypatch.setenv("HAI_TOTAL_CREATION_BUDGET", "400")
    reloaded = importlib.reload(controller_module)
    try:
        assert reloaded.TOTAL_CREATION_BUDGET == 400
    finally:
        monkeypatch.delenv("HAI_TOTAL_CREATION_BUDGET", raising=False)
        importlib.reload(controller_module)


def test_controller_uses_retry_buffer_before_starting_an_iteration():
    from harnesslens.evolution.controller import MIN_ITERATION_START_CREATIONS

    assert MIN_ITERATION_START_CREATIONS == 25
    assert minimum_screen_start_creations("v0") == 25
    assert minimum_screen_start_creations("incumbent-00") == 35
    assert minimum_residual_start_creations("v0") == 17
    assert minimum_residual_start_creations("incumbent-00") == 21


def test_confirmation_budget_covers_fresh_candidate_and_exact_parent():
    assert confirmation_creation_cost(5, parent_version="v0") == 27
    assert confirmation_creation_cost(5, parent_version="incumbent-00") == 27


@pytest.mark.parametrize("fresh_score,decision", [(0.6, "reject_delta"), (0.7, "accept_delta")])
def test_borderline_confirmation_counts_both_equal_paired_batches(tmp_path, fresh_score, decision):
    from harnesslens.core.artifacts import write_json
    from harnesslens.evolution.controller import check_combined_confirmation
    from harnesslens.evolution.main_agent import MainDecision

    comparisons = []
    for label, child_score in (("screen", 0.4), ("fresh", fresh_score)):
        write_json(tmp_path / "experience" / f"{label}_source_index.json", {
            "baseline_by_task": {"target": ["r"]}, "outcomes": {"r": "fail"},
            "rewards": {"r": 0.5}, "evaluation_contract": {"primary_metric": "mean_reward"},
        })
        pair = SimpleNamespace(candidate=SimpleNamespace(output={"metrics": {"mean_reward": child_score}}))
        comparisons.append((pair, label))
    review = MainDecision({"decision": "accept_delta", "selected_version": "candidate"}, "confirm.json", "candidate")
    checked = check_combined_confirmation(review=review, parent_version="v0", metric="mean_reward",
                                          comparisons=comparisons, run_root=tmp_path, label="iteration-01")
    assert checked.output["decision"] == decision
    assert checked.harness_version == ("candidate" if decision == "accept_delta" else "v0")


def test_terminal_screen_requires_separate_confirmation_for_promotion():
    assert _evaluation_requires_confirmation("standard") is True
    assert _evaluation_requires_confirmation("terminal_screen") is True
    assert _evaluation_requires_confirmation("residual_probe") is False


def test_confirmation_can_be_disabled_for_attribution_only_ablation(monkeypatch):
    monkeypatch.setenv("HAI_CONFIRMATION_MODE", "off")

    assert _evaluation_requires_confirmation("standard") is False
    assert _evaluation_requires_confirmation("terminal_screen") is False


def test_reference_metrics_preserve_repeat_order(tmp_path):
    path = tmp_path / "comparison_source_index.json"
    path.write_text(
        json.dumps(
            {
                "outcomes": {
                    "a0": "fail",
                    "a1": "pass",
                    "b0": "pass",
                    "b1": "fail",
                },
                "baseline_by_task": {"a": ["a0", "a1"], "b": ["b0", "b1"]},
            }
        ),
        encoding="utf-8",
    )

    assert reference_metrics_from_comparison_index(path) == {
        "pass_at_1": 0.5,
        "pass_at_2": 1.0,
    }


def test_reference_pass1_uses_all_independent_trials(tmp_path):
    path = tmp_path / "comparison_source_index.json"
    path.write_text(
        json.dumps(
            {
                "outcomes": {
                    "a0": "fail",
                    "a1": "fail",
                    "b0": "pass",
                    "b1": "fail",
                },
                "baseline_by_task": {"a": ["a0", "a1"], "b": ["b0", "b1"]},
            }
        ),
        encoding="utf-8",
    )

    assert reference_metrics_from_comparison_index(path) == {
        "pass_at_1": 0.25,
        "pass_at_2": 0.5,
    }


@pytest.mark.parametrize("source_cell", [
    {"domain": "fdabench"}, {"cell": "fdabench"},
    {"cell": "fdabench", "domain": "all"},
    {"cell": "dataclaw", "domain": "fdabench"},
])
def test_analysis_reuse_requires_exact_baseline_and_charges_source_jobs(tmp_path, source_cell):
    source = tmp_path / "source"
    target = tmp_path / "target"
    trajectories = tmp_path / "trajectories"
    trajectories.mkdir()
    artifacts = []
    for trial in range(2):
        path = trajectories / f"trial-{trial}.jsonl"
        path.write_text(json.dumps({"task_id": "0", "reward": trial}) + "\n")
        artifacts.append({"path": str(path), "evidence_id": f"ev-{trial}"})
    event = tmp_path / "baseline.json"
    event.write_text(
        json.dumps(
            {
                "baseline_fingerprint": {"task_ids": ["0"]},
                "agent_workspace_entry": {"trajectory_artifacts": artifacts},
            }
        ),
        encoding="utf-8",
    )

    for section in ("discovery", "experience", "analyzer"):
        (source / section).mkdir(parents=True)
    (source / "discovery" / "task_explorer.json").write_text("{}")
    (source / "discovery" / "harness_query.json").write_text(
        json.dumps({"harness": "opencode"})
    )
    (source / "discovery" / "task_explorer_input.json").write_text(
        json.dumps(source_cell)
    )
    source_index = {
        "task_ids": ["0"],
        "evidence_refs": ["ev-0", "ev-1"],
    }
    (source / "experience" / "baseline_source_index.json").write_text(
        json.dumps(source_index)
    )
    for name in ("baseline.json", "current.json"):
        (source / "experience" / name).write_text("{}")
    for name in (
        "baseline_reusable.json",
        "baseline_adjustment.json",
        "baseline_experience_dispositions.json",
    ):
        (source / "analyzer" / name).write_text("{}")
    (source / "creation_budget.json").write_text(
        json.dumps(
            {
                "jobs": {
                    "discovery-task-explorer": {
                        "status": "settled",
                        "creation_count": 1,
                    },
                    "discovery-harness-query": {
                        "status": "settled",
                        "creation_count": 1,
                    },
                    "experience-baseline-a": {
                        "status": "settled",
                        "creation_count": 2,
                    },
                    "main-agent-iteration-01": {
                        "status": "settled",
                        "creation_count": 9,
                    },
                }
            }
        )
    )
    analysis_files = {
        path: f"sha-{index}"
        for index, path in enumerate(ANALYSIS_REUSE_WORKFLOW_FILES)
    }
    workflow = {
        "schema": "harnesslens.workflow-source.v1",
        "sha256": "full-workflow",
        "files": analysis_files,
    }
    (source / "workflow_fingerprint.json").write_text(json.dumps(workflow))

    if source_cell.get("cell") == "dataclaw":
        with pytest.raises(ValueError, match="different benchmark cell"):
            prepare_analysis_reuse(source_run=source, target_run=target,
                baseline_event=event, harness="opencode", cell="fdabench",
                workflow_fingerprint=workflow)
        return
    assert prepare_analysis_reuse(
        source_run=source,
        target_run=target,
        baseline_event=event,
        harness="opencode",
        cell="fdabench",
        workflow_fingerprint=workflow,
    ) == 4
    assert (target / "discovery" / "harness_query.json").is_file()
    assert (target / "experience" / "baseline.json").is_file()
    assert json.loads((target / "analysis_reuse.json").read_text())["reused_creations"] == 4


def test_analysis_reuse_rejects_a_different_analysis_workflow(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    source_workflow = {
        "schema": "harnesslens.workflow-source.v1",
        "sha256": "source",
        "files": {
            path: f"sha-{index}"
            for index, path in enumerate(ANALYSIS_REUSE_WORKFLOW_FILES)
        },
    }
    source_workflow["files"][ANALYSIS_REUSE_WORKFLOW_FILES[0]] = "old-analysis"
    (source / "workflow_fingerprint.json").write_text(json.dumps(source_workflow))
    current_workflow = {
        **source_workflow,
        "sha256": "current",
        "files": {
            **source_workflow["files"],
            ANALYSIS_REUSE_WORKFLOW_FILES[0]: "current-analysis",
        },
    }

    with pytest.raises(ValueError, match="analysis workflow differs"):
        prepare_analysis_reuse(
            source_run=source,
            target_run=tmp_path / "target",
            baseline_event=tmp_path / "unused.json",
            harness="opencode",
            cell="fdabench",
            workflow_fingerprint=current_workflow,
        )


def test_frozen_run_only_finalizes_after_budget_and_all_reviews(tmp_path):
    main = tmp_path / "main_agent"
    main.mkdir()
    (main / "iteration-01.json").write_text("{}", encoding="utf-8")

    assert not _can_finalize_frozen_run(tmp_path, {"remaining": 0})
    (main / "iteration-01-review.json").write_text("{}", encoding="utf-8")
    assert not _can_finalize_frozen_run(tmp_path, {"remaining": 1})
    assert _can_finalize_frozen_run(tmp_path, {"remaining": 0})


def test_cumulative_version_advances_only_to_a_direct_child():
    decision = SimpleNamespace(
        output={"candidate": {"parent_version": "v1"}},
        harness_version="v2",
    )

    assert advance_cumulative_version(
        current_version="v1",
        decision=decision,
        review=SimpleNamespace(harness_version="v2"),
    ) == ("v2", True)
    assert advance_cumulative_version(
        current_version="v1",
        decision=decision,
        review=SimpleNamespace(harness_version="v1"),
    ) == ("v1", False)

    with pytest.raises(RuntimeError, match="parent differs"):
        advance_cumulative_version(
            current_version="v0",
            decision=decision,
            review=SimpleNamespace(harness_version="v2"),
        )


def test_candidate_must_extend_the_current_champion_before_rollout():
    decision = SimpleNamespace(
        output={"candidate": {"parent_version": "candidate-01"}},
        harness_version="candidate-02",
    )

    assert_candidate_extends_champion(
        current_version="candidate-01", decision=decision
    )
    with pytest.raises(RuntimeError, match="must extend the current champion"):
        assert_candidate_extends_champion(current_version="v0", decision=decision)


def test_child_cannot_be_promoted_without_independent_confirmation():
    decision = SimpleNamespace(harness_version="candidate-02")
    review = SimpleNamespace(harness_version="candidate-02")

    with pytest.raises(RuntimeError, match="independent confirmation"):
        assert_confirmed_promotion(
            decision=decision,
            review=review,
            confirmation_pair=None,
        )
    assert_confirmed_promotion(
        decision=decision,
        review=review,
        confirmation_pair=SimpleNamespace(),
    )


def test_confirmation_combines_effect_anchors_with_fresh_diverse_canaries(tmp_path):
    (tmp_path / "experience").mkdir()
    (tmp_path / "discovery").mkdir()
    task_ids = ("a", "b", "c", "d", "e", "f", "g", "h")
    evidence_by_task = {
        task_id: [f"{task_id}-0", f"{task_id}-1"] for task_id in task_ids
    }
    outcomes = {
        ref: "pass" for refs in evidence_by_task.values() for ref in refs
    }
    (tmp_path / "experience" / "baseline_source_index.json").write_text(
        json.dumps(
            {
                "task_ids": list(task_ids),
                "evidence_by_task": evidence_by_task,
                "outcomes": outcomes,
            }
        )
    )
    (tmp_path / "experience" / "current.json").write_text(
        json.dumps(
            {
                "reusable": [],
                "needs_adjustment": [
                    {"id": "direct-exp", "evidence_refs": evidence_by_task["b"]}
                ],
            }
        )
    )
    (tmp_path / "discovery" / "task_explorer.json").write_text(
        json.dumps(
            {
                "categories": [
                    {"id": "cat-1", "task_ids": ["a", "f"]},
                    {"id": "cat-2", "task_ids": ["b", "g"]},
                    {"id": "cat-3", "task_ids": ["c", "h"]},
                    {"id": "cat-4", "task_ids": ["d", "e"]},
                ]
            }
        )
    )
    decision = SimpleNamespace(
        output={
            "candidate": {
                "channel_diffs": [
                    {"channel_id": "instructions", "experience_ids": ["direct-exp"]}
                ]
            }
        }
    )
    screen_review = SimpleNamespace(
        output={"evidence": {"recovered_task_ids": ["a"]}}
    )

    selected = select_confirmation_task_ids(
        run_root=tmp_path,
        decision=decision,
        screen_review=screen_review,
        screen_task_ids=("a", "b", "c", "d", "e"),
        task_count=5,
    )

    assert selected[:2] == ("a", "b")
    assert selected[2] == "h"
    assert set(selected[3:]) == {"f", "g"}


def test_confirmation_selection_does_not_overfill_after_fresh_pool_fills_target(
    tmp_path,
):
    (tmp_path / "experience").mkdir()
    (tmp_path / "discovery").mkdir()
    task_ids = ("a", "b", "c", "d", "e", "f", "g", "h", "i", "j")
    evidence_by_task = {
        task_id: [f"{task_id}-0", f"{task_id}-1"] for task_id in task_ids
    }
    (tmp_path / "experience" / "baseline_source_index.json").write_text(
        json.dumps(
            {
                "task_ids": list(task_ids),
                "evidence_by_task": evidence_by_task,
                "outcomes": {
                    ref: "pass"
                    for refs in evidence_by_task.values()
                    for ref in refs
                },
            }
        )
    )
    (tmp_path / "experience" / "current.json").write_text(
        json.dumps({"reusable": [], "needs_adjustment": []})
    )
    (tmp_path / "discovery" / "task_explorer.json").write_text(
        json.dumps({"categories": []})
    )
    decision = SimpleNamespace(output={"candidate": {"channel_diffs": []}})
    screen_review = SimpleNamespace(
        output={"evidence": {"recovered_task_ids": ["a"]}}
    )

    selected = select_confirmation_task_ids(
        run_root=tmp_path,
        decision=decision,
        screen_review=screen_review,
        screen_task_ids=("a", "b", "c", "d", "e", "f"),
        task_count=6,
    )

    assert len(selected) == 6
    assert selected[0] == "a"
    assert set(selected[2:]) == {"g", "h", "i", "j"}


def test_explicit_incumbent_initializes_the_current_champion():
    class Repository:
        def materialize_candidate(self, **kwargs):
            assert kwargs == {
                "base_version": "v0",
                "candidate_label": "incumbent-00",
                "delta": {"instructions": ["Keep prior behavior."]},
            }
            return "incumbent-00"

    version, context, imported_ids = initialize_champion(
        repository=Repository(),
        incumbent_candidates=[
            {
                "id": "incumbent-abc",
                "manifest_delta": {"instructions": ["Keep prior behavior."]},
                "_direct_task_ids": ["7"],
                "_prior_train_evidence": {
                    "recovered_task_ids": ["7"],
                    "preserved_task_ids": ["8"],
                    "attributable_regression_task_ids": [],
                },
            }
        ],
    )

    assert version == "incumbent-00"
    assert imported_ids == {"incumbent-abc"}
    assert context[0]["review_decision"] == "imported_champion"
    assert context[0]["review_evidence"]["recovered_task_ids"] == ["7"]


def test_multiple_incumbents_do_not_silently_choose_a_champion():
    with pytest.raises(ValueError, match="exactly one"):
        initialize_champion(
            repository=object(),
            incumbent_candidates=[{"id": "a"}, {"id": "b"}],
        )


def test_revise_review_queues_candidate_without_accepting_it():
    revision = {"id": "revision-candidate-01", "manifest_delta": {"files": []}}

    assert revision_candidate_from_review(
        {"decision": "revise_delta", "revision_candidate": revision}
    ) == revision
    assert revision_candidate_from_review({"decision": "reject_delta"}) is None

    with pytest.raises(RuntimeError, match="missing"):
        revision_candidate_from_review({"decision": "revise_delta"})


def test_revision_inherits_the_tested_task_evidence():
    revision = revision_candidate_from_review(
        {
            "decision": "revise_delta",
            "revision_candidate": {"id": "revision", "manifest_delta": {"files": []}},
            "evidence": {"recovered_task_ids": ["7"]},
        },
        rollout_task_ids=["8", "7", "8"],
    )

    assert revision["_direct_task_ids"] == ["7", "8"]
    assert revision["_prior_train_evidence"]["recovered_task_ids"] == ["7"]


def test_revision_carries_a_verified_regression_from_the_failed_child():
    review = {
        "decision": "revise_delta",
        "revision_candidate": {"id": "repair"},
        "evidence": {"attributable_regression_task_ids": ["target", "unpaired", "outside"]},
    }
    index = {
        "baseline_by_task": {"target": ["parent-pass"], "unpaired": ["parent-fail"]},
        "candidate_by_task": {"target": ["child-fail", "child-pass"], "unpaired": ["other-fail"]},
        "outcomes": {"parent-pass": "pass", "parent-fail": "fail", "child-fail": "fail",
                     "other-fail": "fail", "child-pass": "pass"},
    }

    revision = revision_candidate_from_review(
        review, rollout_task_ids=["target", "unpaired"], comparison_index=index,
    )

    assert revision["_revision_failures"] == {"child-fail": "target"}


def test_unconfirmed_screen_keeps_parent(tmp_path):
    screen = SimpleNamespace(
        output={
            "decision": "accept_delta",
            "selected_version": "candidate-01",
            "evidence": {"unresolved_findings": []},
            "revision_candidate": {"id": "must-not-survive"},
        }
    )

    review = reject_unconfirmed_candidate(
        screen_review=screen,
        parent_version="incumbent-00",
        output_path=tmp_path / "review.json",
    )

    assert review.output["decision"] == "reject_delta"
    assert review.harness_version == "incumbent-00"
    assert "revision_candidate" not in review.output
    assert "confirmation" in review.output["evidence"]["unresolved_findings"][0]


def test_cached_confirmation_pair_survives_low_budget_resume(tmp_path):
    rollout = tmp_path / "rollout"
    rollout.mkdir()
    label = "iteration-01-confirm-candidate-01"
    (rollout / f"{label}.json").write_text("{}\n", encoding="utf-8")

    assert not _paired_rollout_outputs_exist(
        run_root=tmp_path,
        label=label,
        parent_version="v0",
    )

    (rollout / f"{label}-parent-v0.json").write_text("{}\n", encoding="utf-8")

    assert _paired_rollout_outputs_exist(
        run_root=tmp_path,
        label=label,
        parent_version="v0",
    )


def test_residual_probe_cannot_promote_a_candidate(tmp_path):
    screen = SimpleNamespace(
        output={
            "decision": "accept_delta",
            "selected_version": "candidate-01",
            "evidence": {"unresolved_findings": []},
            "revision_candidate": {"id": "must-not-survive"},
        }
    )

    review = defer_residual_candidate(
        screen_review=screen,
        parent_version="incumbent-00",
        output_path=tmp_path / "review.json",
    )

    assert review.output["decision"] == "reject_delta"
    assert review.output["evidence_disposition"] == "diagnostic_only"
    assert review.harness_version == "incumbent-00"
    assert "revision_candidate" not in review.output
    assert "Residual probe" in review.output["evidence"]["unresolved_findings"][0]


def test_replan_problem_returns_post_analyzer_candidate_to_portfolio():
    candidate = {
        "id": "replan-count-distinct",
        "objective": "Check entity cardinality before choosing COUNT.",
        "observed_terminal_failure": "The query counts rows instead of entities.",
        "causal_hypothesis": "The agent skips a cardinality check.",
        "intervention_point": "developer_instructions",
        "expected_runtime_event": "The agent compares row and distinct-entity counts.",
        "falsifying_observation": "The check occurs but COUNT remains row-level.",
        "channel_plan": [
            {
                "channel_id": "developer_instructions",
                "operation": "append",
                "experience_ids": ["count-failure"],
                "rationale": "The check must be visible before query construction.",
            }
        ],
        "validation": {"local_behavior_checks": ["Uses entity cardinality."]},
    }
    result = replan_candidate_from_review(
        {"decision": "replan_problem", "evidence": {"recovered_task_ids": []}},
        adjustment={"replan_candidate": candidate},
        rollout_task_ids=("task_1037",),
    )

    assert result["id"] == "replan-count-distinct"
    assert result["_portfolio_side"] == "adjustment"
    assert result["_direct_task_ids"] == ["task_1037"]
def test_uncertain_gain_requires_the_verified_action_on_that_same_task():
    from harnesslens.evolution.controller import confirm_observed_uncertainty

    review = {'decision': 'confirm_delta', 'evidence': {'uncertain_recovery_task_ids': ['target']}}
    assert not confirm_observed_uncertainty(review, {'passed': True, 'observed_action_task_ids': ['other']})
    assert not confirm_observed_uncertainty(review, {'passed': False, 'observed_action_task_ids': ['target']})
    assert confirm_observed_uncertainty(review, {'passed': True, 'observed_action_task_ids': ['target']}) == {'target'}
