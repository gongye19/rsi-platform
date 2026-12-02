from types import SimpleNamespace

import pytest

from harnesslens.core.artifacts import read_json, write_json
from harnesslens.core.budget import CreationBudget
from harnesslens.evolution import controller as module
from harnesslens.evolution.main_agent import MainDecision
from harnesslens.evolution.rollout import PairedRolloutResult, RolloutResult


@pytest.mark.parametrize("challenger_wins", [False, True])
@pytest.mark.parametrize("behavior_passes", [True, False])
def test_controller_compares_original_siblings_then_selects_against_current_champion(
    tmp_path, monkeypatch, challenger_wins, behavior_passes
):
    run = tmp_path / "runs" / "train" / "offline"
    run.mkdir(parents=True)
    write_json(
        run / "analyzer" / "baseline_experience_dispositions.json",
        {
            "items": [
                {"experience_id": "experience-A", "candidate_ids": ["proposal-A"]},
                {"experience_id": "experience-B", "candidate_ids": ["proposal-B"]},
            ]
        },
    )
    tasks = [str(index) for index in range(6)]
    controller = object.__new__(module.IterationController)
    controller.repo_root, controller.run_root = tmp_path, run
    controller.harness, controller.promotion_metric = "opencode", "pass_at_1"
    controller.config = SimpleNamespace(cell="offline", train_task_ids=tasks, outcome_authority="authoritative")
    controller.budget = CreationBudget(run / "creation_budget.json", total=1000, baseline_used=0)
    controller.analysis_source_run = None
    controller.initial_harness = None
    controller.incumbent_submissions = ()
    monkeypatch.setenv("HAI_PROPOSAL_PARENT_MODE", "independent")
    monkeypatch.setenv("HAI_DIAGNOSTIC_CREATION_LIMIT", "0")
    monkeypatch.setenv("HAI_CONFIRMATION_MODE", "always")
    monkeypatch.setattr(
        module, "establish_workflow_fingerprint", lambda **kw: {"sha256": "offline-source"}
    )
    monkeypatch.setattr(controller, "_assert_workflow_source", lambda expected: None)
    monkeypatch.setattr(module, "ensure_baseline_event", lambda **kw: run / "baseline.json")
    # This fixture simulates a baseline with failures and tests sibling selection.
    monkeypatch.setattr(module, "baseline_has_no_accuracy_headroom", lambda *args: False)
    monkeypatch.setattr(module, "select_confirmation_task_ids", lambda **kw: tuple(tasks[:5]))
    monkeypatch.setattr(module, "validate_channel_preflight", lambda **kw: {})

    class InitialStage:
        def __init__(self, **kwargs):
            pass

        def run(self, **kwargs):
            return []

        def run_baseline(self, **kwargs):
            pass

    for stage in (
        "DiscoveryModule",
        "ExperienceModule",
        "AnalyzerModule",
        "DiagnosticModule",
        "CellHarnessRepository",
    ):
        monkeypatch.setattr(module, stage, InitialStage)

    class Main:
        def __init__(self, **kwargs):
            self.count = 0

        def decide_and_materialize(self, *, parent_version, label, candidate_label, **kwargs):
            assert parent_version == "v0"
            assert not kwargs["accepted_candidates"]
            self.count += 1
            if self.count > 2:
                raise RuntimeError("Analyzer portfolio has no unattempted candidate")
            source = "A" if self.count == 1 else "B"
            output = {
                "harness_version": candidate_label,
                "evaluation_mode": "standard",
                "candidate": {
                    "parent_version": parent_version,
                    "source_candidate_ids": [f"proposal-{source}"],
                    "channel_diffs": [],
                    "manifest_delta": {},
                },
                "rollout_request": {
                    "task_ids": tasks[:5],
                    "rationale": "Test independent proposal",
                },
            }
            path = write_json(run / "main_agent" / f"{label}.json", output)
            return MainDecision(output, str(path), candidate_label)

        def publish_selected(self, *, selected_version, iteration_history, dispositions_path):
            path = write_json(
                run / "submission" / "final.json",
                {
                    "selected_version": selected_version,
                    "iteration_history": iteration_history,
                },
            )
            return MainDecision(read_json(path), str(path), selected_version)

    calls = []

    class Rollouts:
        def __init__(self, **kwargs):
            pass

        def run_channel_preflight_from_main(self, **kwargs):
            return SimpleNamespace(output={}, output_path="preflight.json")

        def run_pair_from_main(
            self,
            *,
            main_decision,
            label,
            pairing_offset=0,
            reference_version=None,
            task_ids_override=None,
        ):
            decision = read_json(main_decision)
            candidate = decision["harness_version"]
            reference = reference_version or decision["candidate"]["parent_version"]
            calls.append(
                (candidate, reference, pairing_offset, tuple(task_ids_override or tasks[:5]))
            )

            def result(version):
                output = {
                    "harness_version": version,
                    "requested_task_ids": list(task_ids_override or tasks[:5]),
                    "metrics": {"pass_at_1": 0.7},
                    "per_task": {
                        task: {"rewards": [1, 1]} for task in (task_ids_override or tasks[:5])
                    },
                }
                path = write_json(run / "rollout" / f"{label}-{version}.json", output)
                return RolloutResult(output, str(path))

            return PairedRolloutResult(candidate=result(candidate), parent=result(reference))

    def review_pair(*, label, decision, base_version, review_label, **kwargs):
        champion_comparison = label.endswith("champion-post")
        decision_text = (
            "reject_delta" if champion_comparison and not challenger_wins else "accept_delta"
        )
        selected = base_version if decision_text == "reject_delta" else decision.harness_version
        output = {
            "decision": decision_text,
            "selected_version": selected,
            "evidence": {"recovered_task_ids": [tasks[-1]]},
        }
        path = write_json(run / "main_agent" / f"{review_label}.json", output)
        write_json(run / "analyzer" / f"{label}_adjustment.json", {})
        return MainDecision(output, str(path), selected)

    monkeypatch.setattr(module, "MainAgentModule", Main)
    monkeypatch.setattr(module, "RolloutModule", Rollouts)
    class BehaviorReview:
        def __init__(self, **kwargs):
            pass
        def review(self, **kwargs):
            return {"passed": behavior_passes, "review_complete": True,
                    "reason": "Observed recovery" if behavior_passes else "Trigger not observed; hold expansion"}
    monkeypatch.setattr(module, "BehaviorPreflightModule", BehaviorReview)
    monkeypatch.setattr(controller, "_review_pair", review_pair)
    expected = "candidate-02" if challenger_wins else "candidate-01"
    result = controller._run_locked()
    if not behavior_passes:
        assert result.selected_version == "v0"
        assert calls == []  # No large screen, comparison or confirmation may run.
        history = read_json(run / "submission" / "final.json")["iteration_history"]
        assert len(history) == 2
        assert all(row["review_decision"] == "behavior_preflight_deferred" for row in history)
        return
    assert result.selected_version == expected
    assert [(ref, slot) for _, ref, slot, _ in calls] == [
        ("v0", 0),
        ("v0", 2),
        ("v0", 0),
        ("v0", 2),
        ("candidate-01", 4),
    ]
    assert tasks[-1] in calls[-1][3]
    history = read_json(run / "submission" / "final.json")["iteration_history"]
    assert [record["parent_version"] for record in history] == ["v0", "v0"]
    dispositions = read_json(run / "submission" / "experience_dispositions.json")["items"]
    assert [item["experience_id"] for item in dispositions if item["status"] == "materialized"] == [
        "experience-B" if challenger_wins else "experience-A"
    ]
    replay = controller._run_locked()
    assert replay.selected_version == expected
