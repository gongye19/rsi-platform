from __future__ import annotations

import json
import copy
import os
import shutil
import fcntl
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from harnesslens.evolution.analyzer import AnalyzerModule
from harnesslens.core.artifacts import read_json, write_json
from harnesslens.infrastructure.request_meter import comparison_request_limit
from harnesslens.evolution.baseline import ensure_baseline_event
from harnesslens.core.budget import (
    DEFAULT_TOTAL_CREATION_BUDGET,
    CreationBudget,
)
from harnesslens.benchmarks.cell_config import benchmark_config
from harnesslens.harnesses.channel_preflight import (
    ChannelPreflightError,
    validate_channel_preflight,
)
from harnesslens.evolution.discovery import DiscoveryModule
from harnesslens.evolution.diagnostics import DiagnosticModule
from harnesslens.evolution.options import evolution_options
from harnesslens.evolution.candidate_goal import behavior_gate_enabled, integrated_screen_enabled
from harnesslens.evolution.behavior_preflight import BehaviorPreflightModule
from harnesslens.evolution.experience import ExperienceModule
from harnesslens.evolution.incumbent import load_incumbent_candidate
from harnesslens.evolution.main_agent import (
    CandidateMaterializationError,
    ITERATION_RETRY_BUFFER_CREATIONS,
    MIN_CANDIDATE_ITERATION_CREATIONS,
    MIN_RESIDUAL_ROLLOUT_TASKS,
    MIN_STANDARD_ROLLOUT_TASKS,
    MainDecision,
    MainAgentModule,
    NoSupportedCandidate,
    _editor_workspace_delta,
    _required_metric,
    confirmation_mode,
    normalize_promotion_metric,
    paired_confirmation_creation_cost,
    paired_screen_creation_cost,
)
from harnesslens.evolution.rollout import PairedRolloutResult, RolloutModule
from harnesslens.evaluation.rollout_bridge import CellHarnessRepository
from harnesslens.harnesses.harness_workspace import diff_workspace, normalize_workspace_snapshot
from harnesslens.benchmarks.task_data import BaselineDataset
from harnesslens.core.train_protocol import TRAIN_ROLLOUT_REPEATS
from harnesslens.core.workflow_fingerprint import (
    assert_workflow_fingerprint,
    establish_workflow_fingerprint,
)


TOTAL_CREATION_BUDGET = int(
    os.environ.get("HAI_TOTAL_CREATION_BUDGET", DEFAULT_TOTAL_CREATION_BUDGET)
)
MIN_ITERATION_START_CREATIONS = (
    MIN_CANDIDATE_ITERATION_CREATIONS + ITERATION_RETRY_BUFFER_CREATIONS
)
ANALYSIS_REUSE_WORKFLOW_FILES = (
    # Initial Discovery/Experience/Analyzer do not execute diagnostics. Diagnostic
    # drafts are separately validated, never imported by prepare_analysis_reuse.
    "harnesslens/evolution/candidate_goal.py",
    "harnesslens/evolution/analysis_contract.py",
    "harnesslens/evolution/analyzer.py",
    "harnesslens/core/artifacts.py",
    "harnesslens/benchmarks/cell_config.py",
    "harnesslens/evolution/discovery.py",
    "harnesslens/evolution/evidence_access.py",
    "harnesslens/evolution/experience.py",
    "harnesslens/harnesses/harness_query_adapters.py",
    "harnesslens/harnesses/harness_workspace.py",
    "harnesslens/benchmarks/task_data.py",
)


@dataclass(frozen=True)
class ControllerResult:
    selected_version: str
    submission_path: str
    budget: dict


class IterationController:
    def __init__(
        self,
        *,
        repo_root: str | Path,
        run_id: str,
        harness: str = "opencode",
        cell: str = "fdabench",
        incumbent_submissions: tuple[str | Path, ...] = (),
        promotion_metric: str | None = None,
        analysis_source_run: str | Path | None = None,
        initial_harness: str | Path | None = None,
    ):
        comparison_request_limit()
        self.repo_root = Path(repo_root).resolve()
        self.run_root = self.repo_root / "runs" / "train" / str(run_id)
        self.run_root.mkdir(parents=True, exist_ok=True)
        self.harness = str(harness)
        self.initial_harness = initial_harness
        if initial_harness is not None and incumbent_submissions:
            raise ValueError("Choose either initial Harness or incumbent submission")
        self.config = benchmark_config(self.repo_root, cell)
        self.promotion_metric = normalize_promotion_metric(promotion_metric or self.config.primary_metric)
        self.analysis_source_run = (
            _resolve_analysis_source_run(self.repo_root, analysis_source_run)
            if analysis_source_run is not None
            else None
        )
        self.incumbent_submissions = tuple(
            Path(item).resolve() for item in incumbent_submissions
        )
        self.budget = CreationBudget(
            self.run_root / "creation_budget.json",
            total=TOTAL_CREATION_BUDGET,
            baseline_used=len(self.config.train_task_ids) * TRAIN_ROLLOUT_REPEATS,
        )

    def run(self, *, baseline_event: str | Path | None = None) -> ControllerResult:
        with self._controller_lock():
            recovered = self.budget.recover_interrupted_jobs(
                reason="controller process restarted"
            )
            if recovered:
                write_json(
                    self.run_root / "controller_recovery.json",
                    {"recovered_jobs": recovered},
                )
            return self._run_locked(baseline_event=baseline_event)

    def _run_locked(
        self, *, baseline_event: str | Path | None = None
    ) -> ControllerResult:
        workflow = establish_workflow_fingerprint(
            repo_root=self.repo_root,
            run_root=self.run_root,
        )
        self.options = evolution_options(self.run_root)
        workflow_sha256 = str(workflow["sha256"])
        try:
            baseline = ensure_baseline_event(
                repo_root=self.repo_root,
                run_root=self.run_root,
                baseline_event=baseline_event,
                cell=self.config.cell,
                harness=self.harness,
                **({"initial_harness": self.initial_harness} if self.initial_harness is not None else {}),
            )
        except ValueError as exc:
            if (
                str(exc) != "baseline event runtime fingerprint differs from this run"
                or not _can_finalize_frozen_run(self.run_root, self.budget.status())
                or baseline_event is None
            ):
                raise
            baseline = Path(baseline_event).resolve()
            BaselineDataset.from_ingest_event(baseline)
        self._checkpoint("baseline_ready", {"baseline_event": str(baseline)})
        self._assert_workflow_source(workflow_sha256)
        if (
            not self.incumbent_submissions
            and baseline_has_no_accuracy_headroom(baseline, self.config.train_task_ids)
        ):
            # No paid discovery, analysis, candidate execution or TEST is useful
            # for this run's accuracy objective once every independent trial passes.
            dispositions = write_json(
                self.run_root / "submission" / "experience_dispositions.json",
                {"items": [], "reason": "perfect_train_baseline"},
            )
            final = MainAgentModule(
                repo_root=self.repo_root, run_root=self.run_root, budget=self.budget,
                harness=self.harness, cell=self.config.cell,
                promotion_metric=self.promotion_metric,
            ).publish_selected(
                selected_version="v0", iteration_history=[],
                dispositions_path=dispositions,
            )
            self._checkpoint("finalized", {
                "selected_version": "v0", "submission": final.output_path,
                "stop_reason": "perfect_train_baseline",
                "baseline_event": str(baseline),
            })
            return ControllerResult("v0", final.output_path, self.budget.status())
        reusing_analysis = self.analysis_source_run is not None
        if self.analysis_source_run is not None:
            reused_creations = prepare_analysis_reuse(
                source_run=self.analysis_source_run,
                target_run=self.run_root,
                baseline_event=baseline,
                harness=self.harness,
                cell=self.config.cell,
                workflow_fingerprint=workflow,
            )
            self.budget.import_settled_usage(
                "analysis-reuse",
                creation_count=reused_creations,
                metadata={"source_run": str(self.analysis_source_run)},
            )
        DiscoveryModule(
            repo_root=self.repo_root,
            run_root=self.run_root,
            budget=self.budget,
            harness=self.harness,
            cell=self.config.cell,
        ).run(baseline_event=baseline)
        analysis_budget_before = (
            self.budget.status()["created"] if reusing_analysis else None
        )
        self._checkpoint("discovery_complete", {})
        self._assert_workflow_source(workflow_sha256)
        ExperienceModule(
            repo_root=self.repo_root,
            run_root=self.run_root,
            budget=self.budget,
            harness=self.harness,
            cell=self.config.cell,
        ).run_baseline(baseline_event=baseline, label="baseline")
        self._checkpoint("experience_complete", {})
        self._assert_workflow_source(workflow_sha256)
        AnalyzerModule(
            run_root=self.run_root, budget=self.budget, harness=self.harness
        ).run(label="baseline")
        if (
            analysis_budget_before is not None
            and self.budget.status()["created"] != analysis_budget_before
        ):
            raise RuntimeError(
                "reused analysis is incompatible with the current workflow; "
                "refusing to mix cached and regenerated analysis"
            )

        analyzer_dispositions = read_json(
            self.run_root / "analyzer" / "baseline_experience_dispositions.json", default={},
        )
        pending_groups = analyzer_dispositions.get("pending_groups", [])
        analysis_status = {"analyzer_pending_group_count": len(pending_groups)} if pending_groups else {}
        self._checkpoint("analyzer_complete", analysis_status)
        self._assert_workflow_source(workflow_sha256)
        main = MainAgentModule(
            repo_root=self.repo_root,
            run_root=self.run_root,
            budget=self.budget,
            harness=self.harness,
            cell=self.config.cell,
            promotion_metric=self.promotion_metric,
        )
        attempted: list[str] = []
        accepted: list[dict[str, Any]] = []
        revision_candidates: list[dict[str, Any]] = []
        incumbent_candidates = [
            load_incumbent_candidate(
                path,
                cell=self.config.cell,
                harness=self.harness,
                train_task_ids=self.config.train_task_ids,
            )
            for path in self.incumbent_submissions
        ]
        repository = CellHarnessRepository(
            cell=self.config.cell,
            repo_root=self.repo_root,
            run_id=self.run_root.name,
            evidence_root=self.run_root / "rollout_evidence",
            harness=self.harness,
        )
        current_version, champion_context, imported_champion_ids = initialize_champion(
            repository=repository,
            incumbent_candidates=incumbent_candidates,
        )
        proposal_parent = current_version
        diagnostic_pending = self.options.get("diagnostic_strategy", "legacy") == "incremental"
        diagnostic_candidates = []

        def diagnose_remaining():
            if self.options["proposal_parent_mode"] == "cumulative" and current_version != proposal_parent:
                self._checkpoint("diagnosis_deferred", {"reason": "Baseline diagnosis belongs to the previous proposal parent."})
                return
            self._checkpoint("diagnosis_started", {})
            candidates = DiagnosticModule(
                run_root=self.run_root, budget=self.budget, harness=self.harness,
                options=self.options,
            ).run(
                baseline_event=baseline, parent_version=proposal_parent,
                rollout_reserve=(minimum_screen_start_creations(proposal_parent)
                                 + confirmation_creation_cost(5, parent_version=proposal_parent)),
            )
            diagnostic_candidates.extend(candidates)
            revision_candidates.extend(candidates)
            self._checkpoint("diagnosis_complete", {"candidate_count": len(candidates)})

        if not diagnostic_pending:
            diagnose_remaining()
        history: list[dict[str, Any]] = []
        iteration = 1
        while True:
            self._assert_workflow_source(workflow_sha256)
            parent_version = (
                proposal_parent if self.options["proposal_parent_mode"] == "independent"
                else current_version
            )
            selection_required = parent_version != current_version
            selection_controls = sibling_comparison_tasks(
                candidate_tasks=(), history=history, champion=current_version,
            ) if selection_required else ()
            minimum_start = minimum_screen_start_creations(parent_version)
            if selection_required:
                minimum_start += confirmation_creation_cost(
                    min(len(self.config.train_task_ids), MIN_STANDARD_ROLLOUT_TASKS + len(selection_controls)),
                    parent_version=current_version,
                )
                if confirmation_mode() == "always":
                    minimum_start += confirmation_creation_cost(MIN_STANDARD_ROLLOUT_TASKS, parent_version=parent_version)
            label = f"iteration-{iteration:02d}"
            rejection_path = self.run_root / "main_agent" / f"{label}-rejected.json"
            rejected = json.loads(rejection_path.read_text()) if rejection_path.is_file() else None
            resuming = ((self.run_root / "main_agent" / f"{label}.json").exists()
                        or (self.run_root / "main_agent" / f"{label}-search-disposition.json").exists()
                        or rejected is not None)
            if not resuming and self.budget.status()[
                "remaining"
            ] < minimum_start:
                break
            if rejected is not None:
                if (not isinstance(rejected, Mapping) or rejected.get("iteration") != iteration
                    or rejected.get("parent_version") != parent_version or rejected.get("selected_version") != current_version
                    or rejected.get("review_decision") not in {"admission_rejected", "materialization_failed"}
                    or not rejected.get("candidate_id")):
                    raise RuntimeError("cached rejected iteration differs from the current review chain")
                attempted.append(rejected["candidate_id"])
                history.append(rejected)
                self._checkpoint(f"{label}_{rejected['review_decision']}", {"record": rejected, "cached": True})
                iteration += 1
                continue
            try:
                decision = main.decide_and_materialize(
                    label=label,
                    candidate_label=f"candidate-{iteration:02d}",
                    analyzer_label="baseline",
                    parent_version=parent_version,
                    attempted_candidate_ids=attempted,
                    accepted_candidates=[
                        *champion_context,
                        *[item for item in accepted if item["candidate_version"] in selected_version_lineage(parent_version, history)],
                    ],
                    additional_candidates=[
                        *revision_candidates,
                    ],
                    iteration_history=history,
                    require_selection_comparison=selection_required,
                    selection_task_reserve=len(selection_controls),
                )
            except NoSupportedCandidate as exc:
                attempted.extend(identity for identity in exc.candidate_ids if identity not in attempted)
                if diagnostic_pending:
                    diagnostic_pending = False
                    diagnose_remaining()
                    iteration += 1
                    continue
                self._checkpoint("candidate_search_exhausted", {"reason": str(exc)})
                break
            except CandidateMaterializationError as exc:
                attempted.append(exc.candidate_id)
                record = {
                    "iteration": iteration,
                    "candidate_id": exc.candidate_id,
                    "origin_candidate_id": exc.candidate_id,
                    "parent_version": parent_version,
                    "candidate_version": "",
                    "evaluation_mode": exc.stage,
                    "promotion_eligible": False,
                    "promotion_metric": self.promotion_metric,
                    "rollout_task_ids": [],
                    "rollout_metrics": {},
                    "review_decision": (
                        "admission_rejected" if exc.stage == "admission" else "materialization_failed"
                    ),
                    "selected_version": current_version,
                    "review_rationale": exc.reason,
                    "review_evidence": {
                        "recovered_task_ids": [],
                        "preserved_task_ids": [],
                        "attributable_regression_task_ids": [],
                        "unresolved_findings": [exc.reason],
                    },
                    "revision_candidate_id": None,
                }
                write_json(rejection_path, record)
                history.append(record)
                self._checkpoint(
                    f"{label}_{record['review_decision']}",
                    {"record": record, "accepted_count": len(accepted)},
                )
                iteration += 1
                continue
            except RuntimeError as exc:
                if "no unattempted candidate" in str(exc) and diagnostic_pending:
                    diagnostic_pending = False
                    diagnose_remaining()
                    iteration += 1
                    continue
                if "no unattempted candidate" in str(exc) or (
                    "cannot fund a complete cumulative iteration" in str(exc)
                ):
                    break
                raise
            assert_candidate_extends_champion(
                current_version=parent_version,
                decision=decision,
            )
            source_id = str(decision.output["candidate"]["source_candidate_ids"][0])
            attempted.append(source_id)
            rollout_module = RolloutModule(
                repo_root=self.repo_root,
                run_root=self.run_root,
                budget=self.budget,
                cell=self.config.cell,
                harness=self.harness,
            )
            preflight = None
            try:
                preflight = rollout_module.run_channel_preflight_from_main(
                    main_decision=decision.output_path,
                    label=f"{label}-{decision.harness_version}-channel-preflight",
                )
                preflight_report = validate_channel_preflight(
                    decision=decision.output,
                    rollout=preflight.output,
                    output_path=(
                        self.run_root
                        / "channel_preflight"
                        / f"{label}-{decision.harness_version}.json"
                    ),
                )
            except ChannelPreflightError as exc:
                record = {
                    "iteration": iteration,
                    "candidate_id": source_id,
                    "origin_candidate_id": source_id,
                    "parent_version": parent_version,
                    "candidate_version": decision.harness_version,
                    "evaluation_mode": "channel_preflight",
                    "mechanism_identity": decision.output["candidate"].get("mechanism_identity"),
                    "promotion_eligible": False,
                    "promotion_metric": self.promotion_metric,
                    "rollout_task_ids": list(
                        (preflight.output if preflight else {}).get("requested_task_ids") or []
                    ),
                    "rollout_metrics": dict((preflight.output if preflight else {}).get("metrics") or {}),
                    "review_decision": "channel_preflight_failed",
                    "selected_version": current_version,
                    "review_rationale": str(exc),
                    "review_evidence": {
                        "recovered_task_ids": [],
                        "preserved_task_ids": [],
                        "attributable_regression_task_ids": [],
                        "unresolved_findings": [str(exc)],
                        "channel_preflight": exc.report,
                    },
                    "revision_candidate_id": None,
                }
                history.append(record)
                self._checkpoint(
                    f"{label}_channel_preflight_failed",
                    {"record": record, "accepted_count": len(accepted)},
                )
                iteration += 1
                continue
            self._checkpoint(
                f"{label}_channel_preflight_complete",
                {
                    "rollout": preflight.output_path,
                    "report": preflight_report,
                },
            )
            behavior_report = None
            screen_pilots = []
            if behavior_gate_enabled():
                self._assert_workflow_source(workflow_sha256)
                reviewer = BehaviorPreflightModule(
                    run_root=self.run_root, budget=self.budget, harness=self.harness,
                )
                preflight_label = f"{label}-{decision.harness_version}"
                review_options = {"repair_key": preflight_label} if integrated_screen_enabled() else {}
                behavior_report = reviewer.review(decision=decision.output, rollout=preflight.output,
                                                  label=preflight_label, **review_options)
                if integrated_screen_enabled():
                    screen_pilots.append(preflight)
                    followup_label = f"{preflight_label}-channel-preflight-slot-1"
                    assessment = behavior_report.get("assessment") or {}
                    trigger_state = assessment.get("trigger", {}).get("state")
                    if (TRAIN_ROLLOUT_REPEATS >= 2 and behavior_report.get("review_complete")
                        and trigger_state in {"not_observed", "unknown"}
                        and assessment.get("recovery", {}).get("state") != "contradicted"
                        and (self.budget.status()["remaining"] >= 2
                             or rollout_module.can_recover_rollout(followup_label, 1))):
                        try:
                            followup = rollout_module.run_channel_preflight_from_main(
                                main_decision=decision.output_path,
                                label=followup_label, pairing_offset=1,
                            )
                            validate_channel_preflight(decision=decision.output, rollout=followup.output,
                                output_path=self.run_root / "channel_preflight" / f"{preflight_label}-slot-1.json")
                        except ChannelPreflightError as exc:
                            behavior_report = {**behavior_report, "passed": False,
                                               "reason": str(exc), "followup_channel_preflight": exc.report}
                        else:
                            screen_pilots.append(followup)
                            behavior_report = reviewer.review(decision=decision.output, rollout=followup.output,
                                                              label=f"{preflight_label}-slot-1", **review_options)
                self._checkpoint(f"{label}_behavior_preflight_complete", {"report": behavior_report})
                if not behavior_report["passed"]:
                    record = {
                        "iteration": iteration, "candidate_id": source_id,
                        "origin_candidate_id": source_id, "parent_version": parent_version,
                        "candidate_version": decision.harness_version,
                        "evaluation_mode": "behavior_preflight", "promotion_eligible": False,
                        "mechanism_identity": decision.output["candidate"].get("mechanism_identity"),
                        "promotion_metric": self.promotion_metric,
                        "rollout_task_ids": list(preflight.output.get("requested_task_ids") or []),
                        "rollout_metrics": dict(preflight.output.get("metrics") or {}),
                        "screen_pilot_outputs": [pilot.output_path for pilot in screen_pilots],
                        "review_decision": "behavior_preflight_deferred", "selected_version": current_version,
                        "review_rationale": behavior_report["reason"],
                        "review_evidence": {"recovered_task_ids": [], "preserved_task_ids": [],
                            "attributable_regression_task_ids": [],
                            "unresolved_findings": [behavior_report["reason"]],
                            "behavior_preflight": behavior_report},
                        "revision_candidate_id": None,
                    }
                    history.append(record)
                    self._checkpoint(f"{label}_behavior_preflight_deferred", {"record": record})
                    iteration += 1
                    continue
            rollout_pair = rollout_module.run_pair_from_main(
                main_decision=decision.output_path,
                label=f"{label}-{decision.harness_version}",
                **({"pilot_rollouts": screen_pilots} if screen_pilots else {}),
            )
            rollout = rollout_pair.candidate
            self._assert_workflow_source(workflow_sha256)
            self._checkpoint(
                f"{label}_rollout_complete",
                {
                    "rollout": rollout.output_path,
                    "parent_rollout": (
                        rollout_pair.parent.output_path if rollout_pair.parent else None
                    ),
                },
            )
            evaluation_mode = str(decision.output.get("evaluation_mode") or "standard")
            post_label = f"{label}-post"
            screen_review = self._review_pair(
                baseline_event=baseline,
                main=main,
                decision=decision,
                rollout_pair=rollout_pair,
                comparison_label=f"{label}-comparison",
                label=post_label,
                review_label=f"{label}-review",
                base_version=parent_version,
                require_primary_metric_improvement=(
                    evaluation_mode == "terminal_screen"
                ),
            )
            review = screen_review
            confirmation_pair: PairedRolloutResult | None = None
            uncertain_screen = screen_review.output.get('decision') == 'confirm_delta'
            observed_uncertainty = confirm_observed_uncertainty(screen_review.output, behavior_report)
            if (
                evaluation_mode == "residual_probe"
                and str(screen_review.output.get("decision") or "") == "accept_delta"
            ):
                review = defer_residual_candidate(
                    screen_review=screen_review,
                    parent_version=parent_version,
                    output_path=(
                        self.run_root / "main_agent" / f"{label}-residual-deferred.json"
                    ),
                )
            elif uncertain_screen and not observed_uncertainty:
                review = defer_unobserved_gain(screen_review, parent_version, self.run_root / 'main_agent'
                                               / f'{label}-confirmation-unobserved.json')
            elif str(screen_review.output.get("decision") or "") in {
                "accept_delta",
                "confirm_delta",
            } and _evaluation_requires_confirmation(evaluation_mode):
                task_count = len(rollout.output["requested_task_ids"])
                required = (
                    confirmation_creation_cost(
                        task_count, parent_version=parent_version
                    )
                    + ITERATION_RETRY_BUFFER_CREATIONS
                )
                confirmation_label = f"{label}-confirm-{decision.harness_version}"
                confirmation_cached = _paired_rollout_outputs_exist(
                    run_root=self.run_root,
                    label=confirmation_label,
                    parent_version=parent_version,
                )
                if confirmation_cached or self.budget.status()["remaining"] >= required:
                    repeat_matched_screen = uncertain_screen
                    if repeat_matched_screen:
                        # Recheck the same target and preservation set on fresh paired slots.
                        confirmation_task_ids = tuple(rollout.output["requested_task_ids"])
                    else:
                        confirmation_task_ids = select_confirmation_task_ids(
                            run_root=self.run_root, decision=decision, screen_review=screen_review,
                            screen_task_ids=rollout.output["requested_task_ids"], task_count=task_count,
                        )
                    if repeat_matched_screen:
                        plan_path = self.run_root / 'main_agent' / f'{label}-matched-confirmation-plan.json'
                        plan = {'task_ids': list(confirmation_task_ids), 'parent_version': parent_version,
                                'candidate_version': decision.harness_version, 'pairing_offset': TRAIN_ROLLOUT_REPEATS,
                                'repeats_per_side': TRAIN_ROLLOUT_REPEATS,
                                'observed_uncertain_tasks': sorted(observed_uncertainty)}
                        if plan_path.is_file() and read_json(plan_path) != plan:
                            raise ValueError('Matched confirmation plan differs from the frozen paired batch')
                        write_json(plan_path, plan)
                    confirmation_pair = rollout_module.run_pair_from_main(
                        main_decision=decision.output_path,
                        label=confirmation_label,
                        pairing_offset=TRAIN_ROLLOUT_REPEATS,
                        task_ids_override=confirmation_task_ids,
                    )
                    self._checkpoint(
                        f"{label}_confirmation_rollout_complete",
                        {
                            "rollout": confirmation_pair.candidate.output_path,
                            "parent_rollout": (
                                confirmation_pair.parent.output_path
                                if confirmation_pair.parent
                                else None
                            ),
                            "task_ids": list(confirmation_task_ids),
                        },
                    )
                    post_label = f"{label}-confirmation-post"
                    review = self._review_pair(
                        baseline_event=baseline,
                        main=main,
                        decision=decision,
                        rollout_pair=confirmation_pair,
                        comparison_label=f"{label}-confirmation-comparison",
                        label=post_label,
                        review_label=f"{label}-confirmation-review",
                        base_version=parent_version,
                        require_primary_metric_improvement=True,
                    )
                    if repeat_matched_screen and review.output["decision"] == "accept_delta":
                        review = check_combined_confirmation(
                            review=review, parent_version=parent_version, metric=self.promotion_metric,
                            comparisons=[(rollout_pair, f"{label}-comparison"),
                                         (confirmation_pair, f"{label}-confirmation-comparison")],
                            run_root=self.run_root, label=label,
                        )
                else:
                    review = reject_unconfirmed_candidate(
                        screen_review=screen_review,
                        parent_version=parent_version,
                        output_path=(
                            self.run_root
                            / "main_agent"
                            / f"{label}-confirmation-unavailable.json"
                        ),
                    )
            if _evaluation_requires_confirmation(evaluation_mode):
                assert_confirmed_promotion(
                    decision=decision,
                    review=review,
                    confirmation_pair=confirmation_pair,
                )
            parent_review = review
            champion_pair = None
            champion_before = current_version
            if (
                str(parent_review.harness_version) == str(decision.harness_version)
                and parent_version != current_version
            ):
                # A sibling that beats its origin must also beat the current winner.
                # This reference changes only the comparison, never the candidate files.
                base_tasks = (confirmation_pair or rollout_pair).candidate.output["requested_task_ids"]
                champion_tasks = sibling_comparison_tasks(
                    candidate_tasks=base_tasks, history=history, champion=current_version,
                )
                champion_label = f"{label}-champion-comparison-{decision.harness_version}"
                required = confirmation_creation_cost(len(champion_tasks), parent_version=current_version)
                cached = _paired_rollout_outputs_exist(
                    run_root=self.run_root, label=champion_label, parent_version=current_version,
                )
                if cached or self.budget.status()["remaining"] >= required + ITERATION_RETRY_BUFFER_CREATIONS:
                    champion_pair = rollout_module.run_pair_from_main(
                        main_decision=decision.output_path, label=champion_label,
                        pairing_offset=TRAIN_ROLLOUT_REPEATS * 2,
                        task_ids_override=champion_tasks, reference_version=current_version,
                    )
                    post_label = f"{label}-champion-post"
                    review = self._review_pair(
                        baseline_event=baseline, main=main, decision=decision,
                        rollout_pair=champion_pair,
                        comparison_label=f"{label}-champion-comparison",
                        label=post_label, review_label=f"{label}-champion-review",
                        base_version=current_version, require_primary_metric_improvement=True,
                        reference_history=[record for record in history if record.get("candidate_version") in selected_version_lineage(current_version, history)],
                    )
                    review = preserve_champion_gains(
                        review=review, pair=champion_pair,
                        protected_tasks=selection_controls, champion=current_version,
                        output_path=self.run_root / "main_agent" / f"{label}-champion-preservation.json",
                        promotion_metric=self.promotion_metric,
                    )
                else:
                    review = defer_sibling_selection(
                        parent_review=parent_review, champion=current_version,
                        output_path=self.run_root / "main_agent" / f"{label}-champion-unavailable.json",
                    )
            selected_version, advanced = select_iteration_winner(
                champion=current_version, proposal_parent=parent_version,
                candidate=decision.harness_version, review=review,
            )
            effective_rollout = (
                champion_pair.candidate if champion_pair
                else confirmation_pair.candidate if confirmation_pair else rollout
            )
            record = {
                "iteration": iteration,
                "candidate_id": source_id,
                "origin_candidate_id": decision.output["candidate"].get(
                    "origin_candidate_id", source_id
                ),
                "parent_version": parent_version,
                "champion_before": champion_before,
                "candidate_version": decision.harness_version,
                "candidate_side": decision.output.get("selected_candidate_side"),
                "mechanism_identity": decision.output["candidate"].get("mechanism_identity"),
                "goal_review_failure_ref": decision.output["candidate"].get("goal_review_failure_ref"),
                "evaluation_mode": evaluation_mode,
                "promotion_eligible": bool(
                    decision.output.get("promotion_eligible", True)
                ),
                "promotion_metric": self.promotion_metric,
                "channel_diffs": decision.output["candidate"]["channel_diffs"],
                "workspace_diff": decision.output["candidate"].get(
                    "workspace_diff", []
                ),
                "workspace_delta": decision.output["candidate"].get(
                    "workspace_delta", {"files": []}
                ),
                "manifest_delta": decision.output["candidate"].get(
                    "manifest_delta", {}
                ),
                "workspace_sha256": decision.output["candidate"].get(
                    "workspace_sha256", ""
                ),
                "editor_summary": decision.output["candidate"].get("editor_summary"),
                "channel_preflight": preflight_report,
                "behavior_preflight": behavior_report,
                "rollout_task_ids": effective_rollout.output["requested_task_ids"],
                "rollout_task_roles": dict(
                    (decision.output.get("rollout_request") or {}).get("task_roles")
                    or {}
                ),
                "review_decision": review.output["decision"],
                "selected_version": selected_version,
                "main_decision": decision.output_path,
                "rollout_output": effective_rollout.output_path,
                "post_label": post_label,
                "rollout_metrics": dict(effective_rollout.output["metrics"]),
                "review_rationale": review.output.get("rationale"),
                "review_evidence": review.output.get("evidence"),
                "screen_rollout_output": rollout.output_path,
                "screen_rollout_task_ids": rollout.output["requested_task_ids"],
                "screen_rollout_metrics": dict(rollout.output["metrics"]),
                "screen_review_decision": screen_review.output.get("decision"),
                "confirmation_rollout_output": (
                    confirmation_pair.candidate.output_path
                    if confirmation_pair
                    else None
                ),
                "confirmation_rollout_task_ids": (
                    confirmation_pair.candidate.output["requested_task_ids"]
                    if confirmation_pair
                    else None
                ),
                "confirmation_review_decision": (
                    parent_review.output.get("decision") if confirmation_pair else None
                ),
                "champion_comparison_rollout": champion_pair.candidate.output_path if champion_pair else None,
                "champion_comparison_review": review.output_path if champion_pair else None,
                "parent_review_decision": parent_review.output.get("decision"),
                "parent_review_evidence": parent_review.output.get("evidence"),
                "revision_candidate_id": (
                    review.output.get("revision_candidate") or {}
                ).get("id"),
                "replan_candidate_id": None,
            }
            if review.output.get("review_outcome"):
                record["review_outcome"] = review.output["review_outcome"]
            history.append(record)
            current_version = selected_version
            update_selection_metadata(
                run_root=self.run_root, cell=self.config.cell,
                candidate_version=decision.harness_version, champion_before=champion_before,
                selected_version=current_version, review_decision=review.output["decision"],
                parent_review_decision=parent_review.output["decision"],
            )
            if advanced:
                accepted.append(
                    {
                        **record,
                        "manifest_delta": decision.output["candidate"][
                            "manifest_delta"
                        ],
                        "origin_candidate_id": decision.output["candidate"].get(
                            "origin_candidate_id", source_id
                        ),
                    }
                )
            if review.output.get("decision") == "revise_delta" and champion_pair is None:
                comparison_name = (
                    f"{label}-champion-comparison" if champion_pair
                    else f"{label}-confirmation-comparison" if confirmation_pair else f"{label}-comparison"
                )
                comparison_index = json.loads(
                    (self.run_root / "experience" / f"{comparison_name}_source_index.json")
                    .read_text(encoding="utf-8")
                )
                revision = revision_candidate_from_review(
                    review.output,
                    rollout_task_ids=effective_rollout.output["requested_task_ids"],
                    comparison_index=comparison_index,
                )
                if revision.get("_revision_failures"):
                    revision["_revision_reference"] = {
                        "tested_version": decision.harness_version,
                        "parent_version": decision.output["candidate"]["parent_version"],
                        "workspace_delta": decision.output["candidate"].get("workspace_delta", {}),
                        "manifest_delta": decision.output["candidate"].get("manifest_delta", {}),
                    }
                revision_candidates.append(revision)
                revision["_parent_version"] = parent_version
            post_adjustment = json.loads(
                (
                    self.run_root / "analyzer" / f"{post_label}_adjustment.json"
                ).read_text(encoding="utf-8")
            )
            replan = None if champion_pair else replan_candidate_from_review(
                review.output,
                adjustment=post_adjustment,
                rollout_task_ids=effective_rollout.output["requested_task_ids"],
            )
            if replan is not None:
                replan["_parent_version"] = parent_version
                revision_candidates.append(replan)
                record["replan_candidate_id"] = replan["id"]
            self._checkpoint(
                f"{label}_reviewed",
                {"record": record, "accepted_count": len(accepted)},
            )
            iteration += 1

        self._assert_workflow_source(workflow_sha256)
        selected_version = current_version
        selected_lineage = selected_version_lineage(selected_version, history)
        selected_candidate_ids = {
            str(candidate_id)
            for item in accepted
            if item["candidate_version"] in selected_lineage
            for candidate_id in (
                item["candidate_id"],
                item.get("origin_candidate_id", item["candidate_id"]),
            )
        } | imported_champion_ids
        dispositions_path = self._finalize_dispositions(
            selected_candidate_ids=selected_candidate_ids,
            diagnostic_candidates=diagnostic_candidates,
        )
        final = main.publish_selected(
            selected_version=selected_version,
            iteration_history=history,
            dispositions_path=dispositions_path,
        )
        self._checkpoint(
            "finalized",
            {
                "selected_version": final.harness_version,
                "submission": final.output_path,
                **analysis_status,
            },
        )
        return ControllerResult(
            selected_version=final.harness_version,
            submission_path=final.output_path,
            budget=self.budget.status(),
        )

    @contextmanager
    def _controller_lock(self) -> Iterator[None]:
        path = self.run_root / "controller.lock"
        with path.open("a+", encoding="utf-8") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError(
                    f"another controller is already active for run {self.run_root.name}"
                ) from exc
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _assert_workflow_source(self, expected_sha256: str) -> None:
        assert_workflow_fingerprint(
            repo_root=self.repo_root,
            run_root=self.run_root,
            expected_sha256=expected_sha256,
        )

    def _review_pair(
        self,
        *,
        baseline_event: str | Path,
        main: MainAgentModule,
        decision: MainDecision,
        rollout_pair: PairedRolloutResult,
        comparison_label: str,
        label: str,
        review_label: str,
        base_version: str,
        require_primary_metric_improvement: bool,
        reference_history: Sequence[Mapping[str, Any]] = (),
    ) -> MainDecision:
        if base_version != decision.output["candidate"]["parent_version"]:
            repository = CellHarnessRepository(
                cell=self.config.cell, repo_root=self.repo_root, run_id=self.run_root.name,
                evidence_root=self.run_root / "rollout_evidence", harness=self.harness,
            )
            comparison_decision = reference_comparison_decision(
                decision=decision.output, reference_version=base_version,
                reference_workspace=repository.read_workspace_snapshot(base_version),
                candidate_workspace=repository.read_workspace_snapshot(decision.harness_version),
                reference_history=reference_history,
                reference_manifest=repository.read_candidate_snapshot(base_version),
                candidate_manifest=repository.read_candidate_snapshot(decision.harness_version),
            )
            path = write_json(self.run_root / "main_agent" / f"{review_label}-context.json", comparison_decision)
            decision = MainDecision(comparison_decision, str(path), decision.harness_version)
        rollout = rollout_pair.candidate
        comparison = ExperienceModule(
            repo_root=self.repo_root,
            run_root=self.run_root,
            budget=self.budget,
            harness=self.harness,
            cell=self.config.cell,
        ).run_comparison(
            baseline_event=baseline_event,
            rollout_output=rollout.output_path,
            label=comparison_label,
            candidate_validation=decision.output["candidate"].get("validation"),
            reference_rollout_output=(
                rollout_pair.parent.output_path if rollout_pair.parent else None
            ),
        )
        AnalyzerModule(
            run_root=self.run_root,
            budget=self.budget,
            harness=self.harness,
        ).run_post_rollout(
            comparison_label=comparison_label,
            main_decision=decision.output_path,
            rollout_output=rollout.output_path,
            label=label,
            baseline_scope=self.options["post_analysis_scope"],
        )
        return main.finalize(
            tested_main_decision=decision.output_path,
            post_label=label,
            rollout_output=rollout.output_path,
            reference_rollout_metrics=reference_metrics_from_comparison_index(
                comparison.source_index_path
            ),
            require_primary_metric_improvement=require_primary_metric_improvement,
            label=review_label,
            base_version=base_version,
            publish=False,
        )

    def _finalize_dispositions(
        self, *, selected_candidate_ids: set[str], diagnostic_candidates=(),
    ) -> str:
        source = self.run_root / "analyzer" / "baseline_experience_dispositions.json"
        payload = json.loads(source.read_text(encoding="utf-8"))
        diagnostic_refs: dict[str, list[str]] = {}
        for candidate in diagnostic_candidates:
            for plan in candidate["channel_plan"]:
                for experience_id in plan["experience_ids"]:
                    diagnostic_refs.setdefault(str(experience_id), []).append(candidate["id"])
        diagnoses = {}
        for path in (self.run_root / "diagnostics").glob("*.json"):
            record = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(record, Mapping) or not isinstance(record.get("result"), Mapping):
                continue
            for experience_id in record.get("experience_ids") or []:
                diagnoses[str(experience_id)] = {"status": record["result"]["status"], "record": str(path)}
        deferred = {}
        for path in sorted((self.run_root / "main_agent").glob("*-objective-dispositions.json")):
            for candidate in json.loads(path.read_text()).get("deferred_candidates") or []:
                deferred[candidate["candidate_id"]] = candidate
        searches = {}
        for path in sorted((self.run_root / "main_agent").glob("*-search-disposition.json")):
            record = json.loads(path.read_text())
            for disposition in record["dispositions"]:
                searches[disposition["candidate_id"]] = {**disposition, "record": str(path),
                    "parent_version": record["parent_version"]}
        for item in payload["items"]:
            candidates = set(item.get("candidate_ids") or []) | set(diagnostic_refs.get(str(item["experience_id"]), []))
            if str(item["experience_id"]) in diagnoses:
                item["diagnosis"] = diagnoses[str(item["experience_id"])]
            selected = sorted(candidates & selected_candidate_ids)
            item["search_dispositions"] = [searches[candidate] for candidate in sorted(candidates & searches.keys())]
            if selected:
                item["status"] = "materialized"
                item["candidate_ids"] = selected
                item["reason"] = "Included in the final selected version lineage."
            elif not candidates:
                # The Analyzer already distinguished an unsupported edit from invalid output.
                continue
            else:
                item["status"] = "deferred"
                item["reason"] = (
                    "Deferred before editing after TRAIN evidence admission; see search_dispositions. No rollout was run."
                    if candidates <= (deferred.keys() | searches.keys()) and candidates & searches.keys()
                    else
                    "Retained as diagnosis/behavior quality or incomplete recovery plan; not eligible for promotion rollouts."
                    if candidates <= deferred.keys()
                    else
                    "Candidate was not accepted or was not reached within the creation budget."
                )
        payload["objective_dispositions"] = list(deferred.values())
        payload["search_dispositions"] = list(searches.values())
        output = write_json(
            self.run_root / "submission" / "experience_dispositions.json",
            payload,
        )
        return str(output)

    def _checkpoint(self, stage: str, details: dict) -> None:
        import time
        write_json(
            self.run_root / "controller_state.json",
            {
                "stage": str(stage),
                "updated_at": time.time(),
                "details": dict(details),
                "budget": self.budget.status(),
            },
        )


def baseline_has_no_accuracy_headroom(event: str | Path, task_ids: Sequence[str]) -> bool:
    """Require every configured TRAIN repeat to pass, not a rounded/pass@k score."""
    dataset = BaselineDataset.from_ingest_event(event)
    if set(dataset.task_ids) != set(task_ids):
        return False
    seen: set[tuple[str, int]] = set()
    for reference in dataset.trajectory_paths:
        row = json.loads(Path(reference).read_text(encoding="utf-8"))
        trial = row.get("trial")
        reward = row.get("reward")
        if (
            row.get("scope") != "TRAIN"
            or row.get("verifier_completed") is not True
            or row.get("infrastructure_error") is not False
            or isinstance(reward, bool)
            or not isinstance(reward, (int, float))
            or reward != 1
            or isinstance(trial, bool)
            or not isinstance(trial, int)
            or not 0 <= trial < TRAIN_ROLLOUT_REPEATS
        ):
            return False
        key = (row["task_id"], trial)
        if key in seen:
            return False
        seen.add(key)
    return len(seen) == len(task_ids) * TRAIN_ROLLOUT_REPEATS


def _resolve_analysis_source_run(repo_root: Path, source: str | Path) -> Path:
    path = Path(source)
    if not path.is_absolute():
        path = repo_root / "runs" / "train" / path
    resolved = path.resolve()
    if not resolved.is_dir():
        raise ValueError(f"analysis source run does not exist: {resolved}")
    return resolved


def prepare_analysis_reuse(
    *,
    source_run: str | Path,
    target_run: str | Path,
    baseline_event: str | Path,
    harness: str,
    cell: str,
    workflow_fingerprint: Mapping[str, Any],
) -> int:
    source = Path(source_run).resolve()
    target = Path(target_run).resolve()
    if source == target:
        raise ValueError("analysis source run must differ from the target run")
    source_workflow_path = source / "workflow_fingerprint.json"
    if not source_workflow_path.is_file():
        raise ValueError("analysis source is missing workflow provenance")
    source_workflow = json.loads(source_workflow_path.read_text(encoding="utf-8"))
    source_analysis_files = _analysis_workflow_files(source_workflow, side="source")
    current_analysis_files = _analysis_workflow_files(
        workflow_fingerprint, side="current"
    )
    if source_analysis_files != current_analysis_files:
        raise ValueError("analysis workflow differs between source and current runs")
    baseline = BaselineDataset.from_ingest_event(baseline_event)
    source_index_path = source / "experience" / "baseline_source_index.json"
    source_index = json.loads(source_index_path.read_text(encoding="utf-8"))
    if set(str(item) for item in source_index.get("task_ids") or []) != set(
        baseline.task_ids
    ):
        raise ValueError("analysis source uses a different TRAIN task set")
    if set(str(item) for item in source_index.get("evidence_refs") or []) != set(
        baseline.evidence_by_path.values()
    ):
        raise ValueError("analysis source does not use the exact baseline trajectories")

    harness_query = json.loads(
        (source / "discovery" / "harness_query.json").read_text(encoding="utf-8")
    )
    if str(harness_query.get("harness") or "") != str(harness):
        raise ValueError("analysis source uses a different harness")
    task_input = json.loads(
        (source / "discovery" / "task_explorer_input.json").read_text(encoding="utf-8")
    )
    if str(task_input.get("cell") or task_input.get("domain") or "") != str(cell):
        raise ValueError("analysis source uses a different benchmark cell")

    required = [
        source / "discovery" / "task_explorer.json",
        source / "experience" / "baseline.json",
        source_index_path,
        source / "experience" / "current.json",
        source / "analyzer" / "baseline_reusable.json",
        source / "analyzer" / "baseline_adjustment.json",
        source / "analyzer" / "baseline_experience_dispositions.json",
        source / "creation_budget.json",
    ]
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        raise ValueError("analysis source is incomplete: " + ", ".join(missing))

    copy_groups = {
        "discovery": [
            source / "discovery" / "task_explorer.json",
            source / "discovery" / "harness_query.json",
        ],
        "experience": [
            *sorted((source / "experience").glob("baseline*.json")),
            source / "experience" / "current.json",
        ],
        "analyzer": sorted((source / "analyzer").glob("baseline*.json")),
    }
    for section, paths in copy_groups.items():
        destination = target / section
        destination.mkdir(parents=True, exist_ok=True)
        for path in paths:
            shutil.copy2(path, destination / path.name)

    source_budget = json.loads(
        (source / "creation_budget.json").read_text(encoding="utf-8")
    )
    prefixes = (
        "discovery-task-explorer",
        "discovery-harness-query",
        "experience-baseline",
        "analyzer-adjustment-baseline",
        "analyzer-reusable-baseline",
        "analyzer-reusable-plan-baseline",
    )
    reused_creations = sum(
        int(item.get("creation_count") or 0)
        for job_id, item in (source_budget.get("jobs") or {}).items()
        if str(job_id).startswith(prefixes)
        and str(item.get("status") or "") in {"launched", "settled"}
    )
    if reused_creations <= 0:
        raise ValueError("analysis source has no chargeable initial analysis usage")
    write_json(
        target / "analysis_reuse.json",
        {
            "source_run": str(source),
            "baseline_evidence_refs": sorted(baseline.evidence_by_path.values()),
            "harness": str(harness),
            "cell": str(cell),
            "reused_creations": reused_creations,
            "analysis_workflow_files": current_analysis_files,
        },
    )
    return reused_creations


def _analysis_workflow_files(
    workflow: Mapping[str, Any], *, side: str
) -> dict[str, str]:
    files = workflow.get("files")
    if not isinstance(files, Mapping):
        raise ValueError(f"{side} workflow fingerprint has no file inventory")
    missing = [path for path in ANALYSIS_REUSE_WORKFLOW_FILES if path not in files]
    if missing:
        raise ValueError(
            f"{side} workflow fingerprint is missing analysis files: "
            + ", ".join(missing)
        )
    return {path: str(files[path]) for path in ANALYSIS_REUSE_WORKFLOW_FILES}


def reference_metrics_from_comparison_index(path: str | Path) -> dict[str, float]:
    index = json.loads(Path(path).read_text(encoding="utf-8"))
    outcomes = index.get("outcomes") or {}
    by_task = index.get("baseline_by_task") or {}
    if not isinstance(by_task, Mapping) or not by_task:
        raise ValueError("comparison index has no paired reference tasks")
    pass_at_1_successes = 0
    pass_at_1_trials = 0
    pass_at_2 = 0
    for refs in by_task.values():
        ordered = [str(outcomes.get(str(ref)) or "") for ref in refs]
        if not ordered or set(ordered) - {"pass", "fail"}:
            raise ValueError("comparison reference outcomes are incomplete")
        pass_at_1_successes += sum(outcome == "pass" for outcome in ordered)
        pass_at_1_trials += len(ordered)
        pass_at_2 += int("pass" in ordered[:2])
    task_count = len(by_task)
    result = {
        "pass_at_1": pass_at_1_successes / pass_at_1_trials,
        "pass_at_2": pass_at_2 / task_count,
    }

    if (index.get("evaluation_contract") or {}).get("primary_metric") == "mean_reward":
        import math
        raw = index.get("rewards") or {}
        scores = [raw.get(str(ref)) for refs in by_task.values() for ref in refs]
        if any(type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 1 for v in scores):
            raise ValueError("comparison reference rewards are incomplete or invalid")
        result["mean_reward"] = sum(scores) / len(scores)
    return result



def select_confirmation_task_ids(
    *,
    run_root: str | Path,
    decision: Any,
    screen_review: Any,
    screen_task_ids: Sequence[str],
    task_count: int,
) -> tuple[str, ...]:
    """Mix direct effect anchors with fresh, diverse preservation canaries."""

    root = Path(run_root)
    screen = tuple(dict.fromkeys(str(item) for item in screen_task_ids))
    count = int(task_count)
    if count < MIN_STANDARD_ROLLOUT_TASKS or len(screen) < count:
        raise ValueError("confirmation selection requires a complete standard screen")

    source = json.loads(
        (root / "experience" / "baseline_source_index.json").read_text(encoding="utf-8")
    )
    experiences = json.loads(
        (root / "experience" / "current.json").read_text(encoding="utf-8")
    )
    explorer = json.loads(
        (root / "discovery" / "task_explorer.json").read_text(encoding="utf-8")
    )
    evidence_by_task = {
        str(task_id): tuple(str(ref) for ref in refs)
        for task_id, refs in (source.get("evidence_by_task") or {}).items()
    }
    outcomes = {
        str(ref): str(outcome)
        for ref, outcome in (source.get("outcomes") or {}).items()
    }
    evidence_to_task = {
        ref: task_id for task_id, refs in evidence_by_task.items() for ref in refs
    }
    passage_by_id = {
        str(item.get("id") or ""): item
        for section in ("reusable", "needs_adjustment")
        for item in experiences.get(section) or []
        if isinstance(item, Mapping) and item.get("id")
    }
    experience_ids = {
        str(experience_id)
        for channel in decision.output["candidate"].get("channel_diffs") or []
        for experience_id in channel.get("experience_ids") or []
    }
    direct_tasks = {
        evidence_to_task[str(ref)]
        for experience_id in experience_ids
        for ref in passage_by_id.get(experience_id, {}).get("evidence_refs") or []
        if str(ref) in evidence_to_task
    }
    recovered = tuple(
        str(item)
        for item in (
            (screen_review.output.get("evidence") or {}).get("recovered_task_ids") or []
        )
    )
    uncertain = tuple(
        str(item)
        for item in (
            (screen_review.output.get("evidence") or {}).get(
                "uncertain_recovery_task_ids"
            )
            or []
        )
    )

    anchor_limit = min(2, count - 1)
    selected: list[str] = []
    for task_id in (
        *recovered,
        *uncertain,
        *(task for task in screen if task in direct_tasks),
        *screen,
    ):
        if task_id in screen and task_id not in selected:
            selected.append(task_id)
        if len(selected) >= anchor_limit:
            break

    fresh = [
        task_id
        for task_id in source.get("task_ids") or []
        if str(task_id) not in screen
    ]

    def preservation_rank(task_id: str) -> tuple[float, int, str]:
        refs = evidence_by_task.get(str(task_id), ())
        passes = sum(outcomes.get(ref) == "pass" for ref in refs)
        rate = passes / len(refs) if refs else 0.0
        return (-rate, -passes, str(task_id))

    fresh_set = {str(item) for item in fresh}
    stable_set = {
        task_id
        for task_id in fresh_set
        if evidence_by_task.get(task_id)
        and all(outcomes.get(ref) == "pass" for ref in evidence_by_task[task_id])
    }
    categories = [
        (
            str(category.get("id") or f"category-{index}"),
            {str(task_id) for task_id in category.get("task_ids") or []},
        )
        for index, category in enumerate(explorer.get("categories") or [])
        if isinstance(category, Mapping)
    ]
    categories_by_task: dict[str, set[str]] = {}
    for category_id, category_tasks in categories:
        for task_id in category_tasks:
            categories_by_task.setdefault(task_id, set()).add(category_id)
    represented_categories = {
        category_id
        for task_id in selected
        for category_id in categories_by_task.get(task_id, ())
    }
    for pool in (stable_set, fresh_set):
        while len(selected) < count:
            candidates = [task_id for task_id in pool if task_id not in selected]
            if not candidates:
                break
            task_id = min(
                candidates,
                key=lambda item: (
                    -len(categories_by_task.get(item, set()) - represented_categories),
                    *preservation_rank(item),
                ),
            )
            selected.append(task_id)
            represented_categories.update(categories_by_task.get(task_id, ()))
        if len(selected) >= count:
            break
    for task_id in sorted(fresh_set, key=preservation_rank):
        if len(selected) >= count:
            break
        if task_id not in selected:
            selected.append(task_id)
    for task_id in screen:
        if len(selected) >= count:
            break
        if task_id not in selected:
            selected.append(task_id)
    if len(selected) != count:
        raise ValueError("could not construct a complete confirmation task set")
    return tuple(selected)


def _can_finalize_frozen_run(run_root: Path, budget_status: Mapping[str, Any]) -> bool:
    if int(budget_status.get("remaining") or 0) != 0:
        return False
    decisions = sorted((run_root / "main_agent").glob("iteration-??.json"))
    return bool(decisions) and all(
        decision.with_name(f"{decision.stem}-review.json").is_file()
        for decision in decisions
    )


def _evaluation_requires_confirmation(mode: str) -> bool:
    return (
        confirmation_mode() == "always" and str(mode or "standard") != "residual_probe"
    )


def _paired_rollout_outputs_exist(
    *,
    run_root: Path,
    label: str,
    parent_version: str,
) -> bool:
    root = run_root / "rollout"
    return (root / f"{label}.json").is_file() and (
        root / f"{label}-parent-{parent_version}.json"
    ).is_file()


def reference_comparison_decision(
    *,
    decision,
    reference_version,
    reference_workspace,
    candidate_workspace,
    reference_history,
    reference_manifest=None,
    candidate_manifest=None,
):
    result = copy.deepcopy(decision)
    candidate = result["candidate"]
    candidate["proposal_parent_version"] = candidate["parent_version"]
    candidate["reference_version"] = reference_version
    candidate["proposal_channel_diffs"] = candidate["channel_diffs"]
    candidate["reference_removed_changes"] = [
        {
            "version": item["candidate_version"],
            "channel_diffs": item.get("channel_diffs", []),
            "workspace_delta": item.get("workspace_delta", {}),
            "manifest_delta": item.get("manifest_delta", {}),
        }
        for item in reference_history
    ]
    channels: dict[str, set[str]] = {}
    for record in [candidate, *reference_history]:
        for plan in record.get("channel_diffs") or []:
            channels.setdefault(str(plan["channel_id"]), set()).update(
                plan.get("experience_ids") or []
            )
    candidate["channel_diffs"] = [
        {"channel_id": channel, "experience_ids": sorted(refs)}
        for channel, refs in sorted(channels.items())
    ]
    changes = diff_workspace(reference_workspace, candidate_workspace)
    candidate["workspace_diff"] = changes
    candidate["workspace_delta"] = _editor_workspace_delta(candidate_workspace, changes)
    before = {
        (item["scope"], item["path"]): item["content"]
        for item in normalize_workspace_snapshot(reference_workspace)["files"]
    }
    after = {
        (item["scope"], item["path"]): item["content"]
        for item in normalize_workspace_snapshot(candidate_workspace)["files"]
    }
    candidate["comparison_file_contents"] = [
        {
            "scope": item["scope"],
            "path": item["path"],
            "reference": before.get((item["scope"], item["path"])),
            "candidate": after.get((item["scope"], item["path"])),
        }
        for item in changes
    ]
    candidate["comparison_manifest_diff"] = {
        "reference": reference_manifest or {},
        "candidate": candidate_manifest or {},
    }
    return result


def update_selection_metadata(
    *,
    run_root,
    cell,
    candidate_version,
    champion_before,
    selected_version,
    review_decision,
    parent_review_decision,
):
    root = Path(run_root) / "rollout_evidence" / Path(run_root).name / "versions_percell" / cell
    for version in {candidate_version, champion_before} - {"v0"}:
        path = root / version / "meta.json"
        if not path.is_file():
            continue
        meta = json.loads(path.read_text(encoding="utf-8"))
        if version == selected_version:
            status = "accepted"
        elif version == champion_before:
            status = "superseded"
        else:
            status = "review_pending" if review_decision == "review_pending" else "rejected"
        meta.update({"status": status, "temporary_candidate": True})
        if version == candidate_version:
            meta["selection_review"] = {
                "decision": review_decision,
                "parent_review_decision": parent_review_decision,
                "selected_version": selected_version,
            }
        write_json(path, meta)


def preserve_champion_gains(
    *,
    review,
    pair,
    protected_tasks,
    champion,
    output_path,
    promotion_metric="pass_at_1",
) -> MainDecision:
    if review.output.get("decision") != "accept_delta":
        return review
    regressions, missing = [], []
    for task in protected_tasks:
        candidate = (pair.candidate.output.get("per_task") or {}).get(task, {}).get("rewards", [])
        reference = (pair.parent.output.get("per_task") or {}).get(task, {}).get("rewards", [])
        if len(candidate) != TRAIN_ROLLOUT_REPEATS or len(reference) != TRAIN_ROLLOUT_REPEATS:
            missing.append(task)
            continue
        score = (
            sum
            if promotion_metric == "mean_reward"
            else lambda values: sum(float(value) >= 1 for value in values)
        )
        if score(candidate) < score(reference):
            regressions.append(task)
    if not regressions and not missing:
        return review
    payload = dict(review.output)
    payload.update(
        {
            "decision": "reject_delta" if regressions else "review_pending",
            "selected_version": str(champion),
            "rationale": "Fresh sibling comparison did not preserve the champion's demonstrated gains.",
            "champion_preservation": {
                "regressed_task_ids": regressions,
                "missing_task_ids": missing,
            },
        }
    )
    payload.pop("revision_candidate", None)
    for key in ("snapshot_path", "patch_digest", "workspace_digest", "harness_package"):
        payload.pop(key, None)
    path = write_json(output_path, payload)
    return MainDecision(payload, str(path), str(champion))


def sibling_comparison_tasks(*, candidate_tasks, history, champion) -> tuple[str, ...]:
    tasks = list(dict.fromkeys(str(item) for item in candidate_tasks))
    # Retain the champion's demonstrated gains in the challenger comparison.
    lineage = selected_version_lineage(champion, history)
    for record in history:
        if record.get("candidate_version") in lineage:
            for evidence in (record.get("review_evidence"), record.get("parent_review_evidence")):
                for task in (evidence or {}).get("recovered_task_ids") or []:
                    if task not in tasks:
                        tasks.append(str(task))
    return tuple(tasks)


def selected_version_lineage(selected_version, history) -> set[str]:
    parents = {
        record["candidate_version"]: record["parent_version"]
        for record in history
        if record.get("candidate_version")
    }
    lineage = set()
    current = str(selected_version)
    while current in parents:
        if current in lineage:
            raise RuntimeError("cycle in selected candidate lineage")
        lineage.add(current)
        current = str(parents[current])
    lineage.add(current)
    return lineage


def select_iteration_winner(*, champion, proposal_parent, candidate, review) -> tuple[str, bool]:
    selected = str(review.harness_version)
    if selected == str(candidate):
        if review.output.get("decision") != "accept_delta":
            raise RuntimeError("candidate selection requires an accepted comparison")
        return str(candidate), True
    if selected in {str(proposal_parent), str(champion)}:
        return str(champion), False
    raise RuntimeError("review selected an unrelated version")


def defer_sibling_selection(*, parent_review, champion, output_path) -> MainDecision:
    payload = dict(parent_review.output)
    payload.update(
        {
            "decision": "review_pending",
            "selected_version": str(champion),
            "rationale": "Candidate passed against its proposal parent; budget cannot fund a fresh comparison against the current champion.",
            "parent_review": parent_review.output_path,
        }
    )
    payload.pop("revision_candidate", None)
    for key in ("snapshot_path", "patch_digest", "workspace_digest", "harness_package"):
        payload.pop(key, None)
    written = write_json(output_path, payload)
    return MainDecision(payload, str(written), str(champion))


def advance_cumulative_version(
    *, current_version: str, decision: Any, review: Any
) -> tuple[str, bool]:
    parent = str(decision.output["candidate"]["parent_version"])
    child = str(decision.harness_version)
    selected = str(review.harness_version)
    if parent != str(current_version):
        raise RuntimeError(
            "cumulative iteration parent differs from the last accepted version"
        )
    if selected == child:
        return child, True
    if selected == parent:
        return parent, False
    raise RuntimeError(
        "cumulative review selected neither the child nor its direct parent"
    )


def assert_candidate_extends_champion(*, current_version: str, decision: Any) -> None:
    parent = str(decision.output["candidate"]["parent_version"])
    child = str(decision.harness_version)
    if parent != str(current_version) or child in {"", parent, "v0"}:
        raise RuntimeError(
            "candidate must extend the current champion before rollout: "
            f"champion={current_version} parent={parent} child={child}"
        )


def assert_confirmed_promotion(
    *, decision: Any, review: Any, confirmation_pair: Any | None
) -> None:
    if (
        str(review.harness_version) == str(decision.harness_version)
        and confirmation_pair is None
    ):
        raise RuntimeError(
            "candidate promotion requires independent confirmation against its direct parent"
        )


def initialize_champion(
    *,
    repository: CellHarnessRepository,
    incumbent_candidates: list[Mapping[str, Any]],
) -> tuple[str, list[dict[str, Any]], set[str]]:
    """Install one explicit prior winner as the current run's initial champion."""

    if not incumbent_candidates:
        return "v0", [], set()
    if len(incumbent_candidates) != 1:
        raise ValueError("exactly one incumbent submission may initialize a champion")
    candidate = dict(incumbent_candidates[0])
    candidate_id = str(candidate["id"])
    version = repository.materialize_candidate(
        base_version="v0",
        candidate_label="incumbent-00",
        delta=candidate["manifest_delta"],
    )
    prior = dict(candidate.get("_prior_train_evidence") or {})
    context = {
        "candidate_id": candidate_id,
        "origin_candidate_id": candidate_id,
        "candidate_side": "incumbent",
        "candidate_version": version,
        "selected_version": version,
        "review_decision": "imported_champion",
        "rollout_task_ids": list(candidate.get("_direct_task_ids") or []),
        "review_evidence": {
            "recovered_task_ids": list(prior.get("recovered_task_ids") or []),
            "preserved_task_ids": list(prior.get("preserved_task_ids") or []),
            "attributable_regression_task_ids": list(
                prior.get("attributable_regression_task_ids") or []
            ),
        },
        "manifest_delta": dict(candidate["manifest_delta"]),
        "prior_train_evidence": prior,
    }
    return version, [context], {candidate_id}


def minimum_screen_start_creations(parent_version: str) -> int:
    return (
        paired_screen_creation_cost(
            MIN_STANDARD_ROLLOUT_TASKS, parent_version=parent_version
        )
        + ITERATION_RETRY_BUFFER_CREATIONS
    )


def minimum_residual_start_creations(parent_version: str) -> int:
    return (
        paired_screen_creation_cost(
            MIN_RESIDUAL_ROLLOUT_TASKS, parent_version=parent_version
        )
        + ITERATION_RETRY_BUFFER_CREATIONS
    )


def confirmation_creation_cost(task_count: int, *, parent_version: str) -> int:
    del parent_version
    return paired_confirmation_creation_cost(task_count)


def check_combined_confirmation(*, review, parent_version, metric, comparisons, run_root, label):
    deltas = []
    for pair, comparison in comparisons:
        reference = reference_metrics_from_comparison_index(
            run_root / "experience" / f"{comparison}_source_index.json"
        )
        deltas.append(_required_metric(pair.candidate.output["metrics"], metric, side="candidate")
                      - _required_metric(reference, metric, side="reference"))
    combined = sum(deltas) / len(deltas)
    payload = dict(review.output, matched_confirmation={"metric": metric, "paired_deltas": deltas,
                                                       "combined_delta": combined})
    if combined <= 1e-12:
        payload.update(decision="reject_delta", selected_version=parent_version,
                       rationale="Keep the parent: the equally sized screen and fresh matched confirmation "
                                 "do not show a positive combined primary-metric gain.")
    path = write_json(run_root / "main_agent" / f"{label}-matched-confirmation.json", payload)
    return MainDecision(payload, str(path), str(payload["selected_version"]))


def confirm_observed_uncertainty(review, behavior_report):
    report = behavior_report or {}
    evidence = review.get('evidence') or {}
    if review.get('decision') != 'confirm_delta' or report.get('passed') is not True or evidence.get('attributable_regression_task_ids'):
        return set()
    return set(evidence.get('uncertain_recovery_task_ids') or ()) & set(report.get('observed_action_task_ids') or ())


def defer_unobserved_gain(screen_review, parent_version, path):
    reason = 'The uncertain gain lacks a verified intervention on the affected TRAIN task; keep the parent without adding trials.'
    output = dict(screen_review.output, decision='review_pending', selected_version=parent_version, rationale=reason)
    evidence = output.get('evidence') or {}
    output['evidence'] = {**evidence, 'unresolved_findings': [*(evidence.get('unresolved_findings') or []), reason]}
    return MainDecision(output, str(write_json(path, output)), parent_version)


def reject_unconfirmed_candidate(
    *, screen_review: MainDecision, parent_version: str, output_path: Path
) -> MainDecision:
    payload = dict(screen_review.output)
    payload["decision"] = "reject_delta"
    payload["selected_version"] = str(parent_version)
    payload["rationale"] = (
        "The screen passed, but independent confirmation was not affordable. "
        "Keep the current champion rather than promote provisional evidence."
    )
    evidence = dict(payload.get("evidence") or {})
    unresolved = list(evidence.get("unresolved_findings") or [])
    unresolved.append(
        "Fresh-seed confirmation was not run within the remaining budget."
    )
    evidence["unresolved_findings"] = unresolved
    payload["evidence"] = evidence
    payload.pop("revision_candidate", None)
    written = write_json(output_path, payload)
    return MainDecision(payload, str(written), str(parent_version))


def defer_residual_candidate(
    *, screen_review: MainDecision, parent_version: str, output_path: Path
) -> MainDecision:
    payload = dict(screen_review.output)
    payload["decision"] = "reject_delta"
    payload["selected_version"] = str(parent_version)
    payload["rationale"] = (
        "The residual probe is diagnostic-only. Keep the current champion until "
        "the candidate receives a standard screen and independent confirmation."
    )
    payload["evidence_disposition"] = "diagnostic_only"
    evidence = dict(payload.get("evidence") or {})
    unresolved = list(evidence.get("unresolved_findings") or [])
    unresolved.append("Residual probe evidence cannot satisfy the promotion contract.")
    evidence["unresolved_findings"] = unresolved
    payload["evidence"] = evidence
    payload.pop("revision_candidate", None)
    written = write_json(output_path, payload)
    return MainDecision(payload, str(written), str(parent_version))


def revision_candidate_from_review(
    review_output: Mapping[str, Any],
    *,
    rollout_task_ids: list[str] | tuple[str, ...] = (),
    comparison_index: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    if str(review_output.get("decision") or "") != "revise_delta":
        return None
    revision = review_output.get("revision_candidate")
    if not isinstance(revision, Mapping):
        raise RuntimeError("revise_delta review is missing its revision candidate")
    result = dict(revision)
    if rollout_task_ids:
        result["_direct_task_ids"] = sorted({str(item) for item in rollout_task_ids})
        result["_prior_train_evidence"] = dict(review_output.get("evidence") or {})
    if comparison_index is not None:
        evidence = result.get("_prior_train_evidence", {})
        outcomes = comparison_index["outcomes"]
        regressed = set(evidence.get("attributable_regression_task_ids") or ()) & set(rollout_task_ids)
        failures = {
            ref: task_id
            for task_id in sorted(regressed)
            if any(outcomes.get(ref) == "pass" for ref in comparison_index["baseline_by_task"].get(task_id, ()))
            for ref in comparison_index["candidate_by_task"].get(task_id, ())
            if outcomes.get(ref) == "fail"
        }
        if failures:
            result["_revision_failures"] = failures
    return result


def replan_candidate_from_review(
    review_output: Mapping[str, Any],
    *,
    adjustment: Mapping[str, Any],
    rollout_task_ids: Sequence[str] = (),
) -> dict[str, Any] | None:
    if str(review_output.get("decision") or "") != "replan_problem":
        return None
    candidate = adjustment.get("replan_candidate")
    if not isinstance(candidate, Mapping):
        raise RuntimeError("replan_problem review is missing the Analyzer candidate")
    result = dict(candidate)
    result["_portfolio_side"] = "adjustment"
    result["_direct_task_ids"] = sorted(
        {str(item) for item in rollout_task_ids if str(item)}
    )
    result["_conversion_task_ids"] = sorted(
        {
            str(item.get("task_id") or "")
            for item in (adjustment.get("primary_problem") or {}).get(
                "task_assessments"
            )
            or []
            if isinstance(item, Mapping)
            and str(item.get("status") or "")
            in {"still_failing", "mixed", "regressed"}
            and int((item.get("outcome_summary") or {}).get("candidate_pass_count") or 0)
            == 0
            and str(item.get("task_id") or "")
        }
    )
    result["_prior_train_evidence"] = dict(review_output.get("evidence") or {})
    return result
