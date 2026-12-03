import json

import pytest

from harnesslens.evolution.analyzer import (
    ADJUSTMENT_ANALYZER_SYSTEM,
    AnalyzerModule,
    POST_ADJUSTMENT_ANALYZER_SYSTEM,
    POST_REUSABLE_ANALYZER_SYSTEM,
    REUSABLE_ANALYZER_SYSTEM,
    _validate_candidate,
    _post_candidate_context,
    _query_channel_contracts,
    _rollout_channel_usage,
    analyzer_retry_context,
    build_experience_dispositions,
    canonicalize_analyzer_output,
    canonicalize_candidate_tool_checks,
    canonicalize_post_analyzer_output,
    combine_adjustment_outputs,
    combine_reusable_outputs,
    conservative_post_analyzer_fallback,
    partition_adjustment_experiences,
    validate_analyzer_output,
    validate_reusable_plan,
    validate_post_analyzer_output,
)


@pytest.mark.parametrize("empty_side", ["reusable", "adjustment"])
def test_baseline_analyzer_handles_an_empty_section_without_a_model_call(tmp_path, monkeypatch, empty_side):
    from harnesslens.core.budget import CreationBudget
    from harnesslens.evolution import analyzer

    budget = CreationBudget(tmp_path / "creation_budget.json", total=30, baseline_used=0)
    module = AnalyzerModule(run_root=tmp_path, budget=budget)
    def unexpected_model_call(**kwargs):
        pytest.fail("An empty experience section should not start a model")
    monkeypatch.setattr(analyzer, "IntelligentHarnessRunner", unexpected_model_call)
    discovery = {"harness_query": {}, "task_categories": {}}
    run_empty = getattr(module, f"_run_{empty_side}_partitioned")
    output = run_empty(label="baseline", experiences=[], discovery=discovery)
    validate_analyzer_output(output, side=empty_side, experience_ids=(), channel_ids=set())
    assert output["candidates"] == []
    assert budget.status()["used"] == 0
    assert json.loads((module.root / f"baseline_{empty_side}.json").read_text()) == output
    if empty_side == "reusable":
        assert json.loads((module.root / "baseline_reusable_plan.json").read_text()) == {"groups": []}
        validate_reusable_plan({"groups": []}, experience_ids=())
        with pytest.raises(ValueError):
            validate_reusable_plan({"groups": []}, experience_ids=("experience",))


@pytest.mark.parametrize("failure", ["malformed_output", "process_error"])
def test_failed_group_is_independent_and_its_receipt_is_reusable(tmp_path, monkeypatch, failure):
    from types import SimpleNamespace
    from harnesslens.core.artifacts import read_json, write_json
    from harnesslens.core.budget import CreationBudget
    from harnesslens.evolution import analyzer

    module = AnalyzerModule(run_root=tmp_path, budget=CreationBudget(
        tmp_path / "creation_budget.json", total=30, baseline_used=0,
    ))
    experiences = [{"id": "valid"}, {"id": "invalid"}]
    write_json(tmp_path / "experience/current.json", {"reusable": experiences, "needs_adjustment": []})
    write_json(tmp_path / "discovery/task_explorer.json", {})
    write_json(tmp_path / "discovery/harness_query.json", {})
    write_json(tmp_path / "discovery/task_explorer_input.json", {"environment": {}})
    monkeypatch.setattr(module, "_run_reusable_plan", lambda **kw: {"groups": [
        {"id": item["id"], "experience_ids": [item["id"]]} for item in kw["experiences"]
    ]})
    calls = []

    class Runner:
        def __init__(self, **kwargs):
            pass

        def run_json(self, *, job_id, input_payload, validator, **kwargs):
            experience_id = input_payload["experiences"][0]["id"]
            calls.append(experience_id)
            if experience_id == "invalid":
                module.budget.reserve_job(job_id)
                module.budget.mark_launched(job_id)
                module.budget.settle_job(job_id, outcome=failure)
                workspace = tmp_path / "intelligent_jobs" / job_id
                draft = write_json(workspace / "opencode.stdout", {
                    "coverage": {"experience_ids": ["invalid"], "public_environment_reviewed": True},
                    "candidates": [],
                })
                write_json(workspace / "interaction_manifest.json", {"outcome": failure, "validation_error": "bad attempt"})
                return SimpleNamespace(output=None, outcome=failure, validation_error="bad attempt",
                                       stdout_path=draft)
            abstention = {
                "coverage": {"experience_ids": ["valid"], "public_environment_reviewed": True},
                "candidates": [],
                "unresolved_experiences": [{"experience_id": "valid", "reason": "No available edit channel"}],
            }
            validator(abstention)
            return SimpleNamespace(output=abstention, outcome="completed")

    monkeypatch.setattr(analyzer, "IntelligentHarnessRunner", Runner)
    if failure == "process_error":
        with pytest.raises(RuntimeError, match="process_error"):
            module.run()
        return

    result = module.run()
    assert result.reusable["coverage"]["experience_ids"] == ["valid"]
    assert result.reusable["pending_groups"][0]["experience_ids"] == ["invalid"]
    dispositions_path = module.root / "baseline_experience_dispositions.json"
    dispositions = read_json(dispositions_path)
    assert [(item["status"], item["experience_id"]) for item in dispositions["items"]] == [
        ("deferred", "valid"), ("review_pending", "invalid"),
    ]
    assert dispositions["items"][0]["reason"] == "No available edit channel"
    assert calls.count("invalid") == 3 and calls.count("valid") == 1
    (module.root / "baseline_reusable.json").unlink()
    assert module.run().reusable == result.reusable
    assert calls.count("invalid") == 3 and calls.count("valid") == 1
    # Simulate a stop after the third model job archived its response, before the group receipt.
    (module.root / "baseline_reusable.json").unlink()
    (module.root / "baseline-invalid_reusable_state.json").unlink()
    assert module.run().reusable == result.reusable
    assert calls.count("invalid") == 3 and calls.count("valid") == 1


def test_raw_train_evidence_is_bounded_and_staged_with_its_independent_control(tmp_path):
    from harnesslens.core.artifacts import canonical_json_bytes, read_json, write_json
    from harnesslens.evolution.evidence_access import analyzer_evidence
    from harnesslens.harnesses.runner import _stage_experience_read_files

    evidence = {
        "task_ids": ["q"], "evidence_by_task": {"q": ["failed", "passed"]},
        "outcomes": {"failed": "fail", "passed": "pass"}, "trajectory_paths_by_evidence": {},
    }
    for ref in ("failed", "passed"):
        evidence["trajectory_paths_by_evidence"][ref] = str(write_json(tmp_path / f"{ref}.json", {
            "task_id": "q", "scope": "TRAIN", "submission_source": "artifact", "answer": f"actual {ref}",
            "expected_answer": "hidden-reference", "messages": [
                {"role": "assistant", "reasoning_content": "private reasoning", "tool_calls": [{"name": "lookup"}]},
                {"role": "tool", "content": f"lookup output {ref}"},
            ],
        }))
    experiences = [{"id": "issue", "evidence_refs": ["failed"]}]
    clips, paths = analyzer_evidence(evidence, experiences, side="adjustment", max_bytes=6000,
                                     page_root=tmp_path / "experience/analyzer_inputs")
    assert [item["evidence_ref"] for item in clips] == ["failed", "passed"]
    assert clips[0]["messages"][1]["message"]["content"] == "lookup output failed"
    assert len(canonical_json_bytes(clips)) <= 6000
    payload = {"task_bundle_paths": paths}
    _stage_experience_read_files(payload, tmp_path, tmp_path / "job")
    manifest = read_json(payload["task_bundle_paths"][0])
    encoded = json.dumps(manifest)
    assert manifest["trials"][0]["graded_submission"] == "actual failed"
    assert "hidden-reference" not in encoded and "private reasoning" not in encoded
    assert all("/job/experience_inputs/" in page["path"] for page in manifest["message_pages"])
    raw = read_json(evidence["trajectory_paths_by_evidence"]["failed"])
    write_json(evidence["trajectory_paths_by_evidence"]["failed"], {**raw, "scope": "TEST"})
    with pytest.raises(ValueError, match="frozen TRAIN trial"):
        analyzer_evidence(evidence, experiences, side="adjustment", max_bytes=6000)


def test_proposal_evidence_prefers_cited_original_location_under_page_limit(tmp_path, monkeypatch):
    from harnesslens.core.artifacts import read_json, write_json
    from harnesslens.evolution import evidence_access

    messages = [{"role": "tool", "content": "large unrelated result " * 300}] * 20
    messages[14] = {"role": "tool", "content": "Previous lookup had already returned the requested denominator."}
    trace = write_json(tmp_path / "train.json", {"task_id": "q", "scope": "TRAIN", "messages": messages})
    index = {"task_ids": ["q"], "evidence_by_task": {"q": ["ev"]}, "outcomes": {"ev": "fail"},
             "trajectory_paths_by_evidence": {"ev": str(trace)}}
    passage = {"evidence_refs": ["ev"], "evidence_locations": [
        {"evidence_ref": "other-trial", "sequence": 0}, {"evidence_ref": "ev", "sequence": 14},
    ]}
    monkeypatch.setattr(evidence_access, "ANALYZER_PAGED_BYTES", 2000)
    excerpts, paths = evidence_access.analyzer_evidence(
        index, [passage], side="adjustment", max_bytes=5000, page_root=tmp_path / "evidence",
    )
    assert excerpts[0]["requested_sequences"] == [14]
    assert excerpts[0]["excerpt_status"] == "partial"
    manifest = read_json(paths[0])
    assert manifest["trials"][0]["source_messages_partial"] is True
    page, = manifest["message_pages"]
    assert page["trace_sequence"] == 14
    message = json.loads("".join(read_json(page["path"])["message_json_fragments"]))
    assert message["content"] == messages[14]["content"]


def test_proposal_evidence_keeps_user_submission_constraints_when_sampling(tmp_path, monkeypatch):
    from harnesslens.core.artifacts import canonical_json_bytes, read_json, write_json
    from harnesslens.evolution import evidence_access

    requirement = "Return a number without units."
    user_message = "What is the requested ratio? " + "public context " * 70 + requirement
    trace = write_json(tmp_path / "train.json", {
        "scope": "TRAIN", "task_id": "q", "expected_answer": "PRIVATE_REFERENCE",
        "messages": [
            {"role": "system", "content": "PRIVATE_SYSTEM_PROMPT"},
            {"role": "user", "content": user_message},
            *[{"role": "tool", "content": "large result " * 300}] * 20,
        ],
    })
    index = {"task_ids": ["q"], "evidence_by_task": {"q": ["ev"]},
             "trajectory_paths_by_evidence": {"ev": str(trace)}}
    monkeypatch.setattr(evidence_access, "ANALYZER_PAGED_BYTES", 1800)
    excerpts, paths = evidence_access.analyzer_evidence(
        index, [{"evidence_refs": ["ev"]}], side="adjustment", max_bytes=2400, page_root=tmp_path / "evidence",
    )
    assert len(canonical_json_bytes(excerpts)) <= 2400
    user_excerpt = next(message for message in excerpts[0]["messages"] if message["sequence"] == 1)
    assert requirement in user_excerpt["content_suffix"]
    manifest = read_json(paths[0])
    page, = manifest["message_pages"]
    assert page["trace_sequence"] == 1 and page["role"] == "user"
    original = json.loads("".join(read_json(page["path"])["message_json_fragments"]))
    assert original["content"] == user_message
    assert "PRIVATE_" not in json.dumps([excerpts, manifest, original])


def test_query_channel_contracts_exclude_conditional_surfaces():
    contracts = _query_channel_contracts(
        {
            "modifiable_modules": [
                {"id": "project_instructions", "status": "modifiable"}
            ],
            "mcp_editable_points": [
                {"id": "mcp_tool_description", "status": "conditional"}
            ],
        }
    )

    assert set(contracts) == {"project_instructions"}


def test_adjustment_prompt_delegates_concrete_files_to_harness_editor():
    assert (
        "evidence supports a concrete behavior hypothesis" in ADJUSTMENT_ANALYZER_SYSTEM
    )
    assert "Editor owns concrete native changes" in ADJUSTMENT_ANALYZER_SYSTEM
    assert (
        "do not write harness\nfiles or `manifest_delta`" in ADJUSTMENT_ANALYZER_SYSTEM
    )
    assert (
        '"manifest_delta"'
        not in ADJUSTMENT_ANALYZER_SYSTEM.split("Return exactly:", 1)[1]
    )


def test_analyzer_prompts_require_atomic_behavior_hypotheses():
    assert "one atomic behavior\nhypothesis" in REUSABLE_ANALYZER_SYSTEM
    assert "exactly one problem" in ADJUSTMENT_ANALYZER_SYSTEM
    assert (
        "independent problem fixes must remain separate" in ADJUSTMENT_ANALYZER_SYSTEM
    )


def test_analyzer_prompts_compile_minimal_causal_invariants():
    assert "smallest causal invariant" in REUSABLE_ANALYZER_SYSTEM
    assert "smallest causal invariant" in ADJUSTMENT_ANALYZER_SYSTEM
    assert "incidental syntax" in REUSABLE_ANALYZER_SYSTEM


def test_post_analyzers_use_channel_specific_observability():
    for prompt in (POST_REUSABLE_ANALYZER_SYSTEM, POST_ADJUSTMENT_ANALYZER_SYSTEM):
        assert "startup-visible" in prompt
        assert "not invoked" in prompt
        assert "on-demand" in prompt


@pytest.mark.parametrize("invalid_replan", [None, {"channel_plan": []}, "not an object"])
def test_post_analyzer_canonicalization_copies_metric_outcomes(invalid_replan):
    output = {
        "coverage": {},
        "replan_candidate": invalid_replan,
        "primary_problem": {
            "task_assessments": [
                {
                    "task_id": "task-a",
                    "status": "stable_success",
                    "relation": "attributed",
                    "evidence_refs": ["ev-a"],
                    "reason": "Visible behavior improved in the candidate trial set.",
                }
            ],
            "channel_attribution": {
                "relation": "attributed",
                "channel_ids": ["skills"],
                "reason": "The skill was invoked on the changed behavior.",
            },
            "summary": "The target behavior improved.",
            "local_recovery": "The target behavior became consistent.",
            "recommendation": "accept",
            "further_rollout_needed": False,
        },
    }
    summary = {
        "task-a": {
            "reference_pass_count": 1,
            "reference_trial_count": 2,
            "candidate_pass_count": 2,
            "candidate_trial_count": 2,
        }
    }

    canonical = canonicalize_post_analyzer_output(
        output,
        side="adjustment",
        baseline_ids=("exp-a",),
        comparison_ids=("cmp-a",),
        task_statuses={"task-a": "stable_success"},
        changed_channels={"skills"},
        task_outcomes=summary,
        available_channel_ids={"skills", "mcp_tool_description"},
    )

    assert (
        canonical["primary_problem"]["task_assessments"][0]["outcome_summary"]
        == summary["task-a"]
    )
    assert canonical["primary_problem"]["task_assessments"][0]["relation"] == "attributed"
    assert canonical["replan_candidate"] is None
    assert ("discarded_replan_error" in canonical) == (invalid_replan is not None)
    validate_post_analyzer_output(
        canonical,
        side="adjustment",
        baseline_ids=("exp-a",),
        comparison_ids=("cmp-a",),
        task_statuses={"task-a": "stable_success"},
        changed_channels={"skills"},
        task_outcomes=summary,
    )


def test_new_candidate_scope_requires_a_distinct_exclusion_and_complete_tool_check():
    validation = {"local_behavior_checks": ["Verify the governing time basis."]}
    candidate = {
        "id": "scope",
        "objective": "Resolve the governing time basis",
        "channel_plan": [{"channel_id": "skills", "experience_ids": ["exp"], "operation": "Resolve the time basis", "rationale": "A reusable lookup procedure"}],
        "validation": validation,
    }
    options = {"experience_ids": {"exp"}, "channel_ids": {"skills"}}
    _validate_candidate(candidate, **options)
    with pytest.raises(ValueError, match="nonempty trigger"):
        _validate_candidate(candidate, require_behavior_scope=True, **options)
    validation.update(
        trigger="The installation date depends on an ambiguous policy clock.",
        out_of_scope=" The installation date depends on an ambiguous policy clock. ",
        preservation_check="Verify the independent quantity cap.",
    )
    with pytest.raises(ValueError, match="must be distinct"):
        _validate_candidate(candidate, require_behavior_scope=True, **options)
    validation["out_of_scope"] = "A quote asks only whether a quantity exceeds the cap."
    validation["tool_checks"] = {"preservation": {"tool": "lookup", "contains": "cap"}}
    with pytest.raises(ValueError, match="optional argument and literal"):
        _validate_candidate(candidate, require_behavior_scope=True, **options)
    validation["tool_checks"]["preservation"]["argument"] = "query"
    _validate_candidate(candidate, require_behavior_scope=True, **options)


def test_optional_tool_check_normalization_keeps_one_unambiguous_check():
    target = {"tool": "search", "argument": "query", "contains": "source table"}
    candidate = {
        "id": "fixture",
        "validation": {
            "trigger": "A lookup has no result",
            "out_of_scope": "The query result already exists",
            "preservation_check": "Preserve the existing lookup",
            "local_behavior_checks": ["Observe tool result"],
            "tool_checks": {
                "target": [target],
                "preservation": [{"tool": "lookup"}, {"tool": "search"}],
            },
        },
    }
    normalized = canonicalize_candidate_tool_checks(candidate)
    assert normalized["validation"]["tool_checks"] == {"target": target}
    assert normalized["validation"]["discarded_tool_check_roles"] == ["preservation"]
    assert normalized["validation"]["trigger"] == candidate["validation"]["trigger"]
    assert candidate["validation"]["tool_checks"]["target"] == [target]
    assert canonicalize_candidate_tool_checks(normalized) == normalized


def test_analyzer_retry_context_carries_the_exact_validator_error():
    context = analyzer_retry_context("candidate requires a nonempty manifest_delta")

    assert context.startswith(
        "Previous output failed validation: candidate requires a nonempty manifest_delta."
    )
    assert "evidence-backed editor brief" in context
    assert "do not write manifest_delta" in context
    assert "never put multiple channel_id/operation/experience_ids fields" in context


def test_reusable_plan_partitions_every_experience_once():
    plan = {
        "groups": [
            {"id": "orders", "experience_ids": ["exp-a"]},
            {"id": "returns", "experience_ids": ["exp-b"]},
        ]
    }
    validate_reusable_plan(plan, experience_ids=("exp-a", "exp-b"))

    plan["groups"][1]["experience_ids"] = ["exp-a"]
    with pytest.raises(ValueError, match="partition every experience"):
        validate_reusable_plan(plan, experience_ids=("exp-a", "exp-b"))


def test_reusable_group_outputs_keep_one_candidate_per_source_hypothesis():
    first = _candidate()
    second = _candidate()
    second["id"] = "route-b"
    second["channel_plan"][0]["experience_ids"] = ["exp-b"]
    second["manifest_delta"]["files"][0] = {
        "path": ".opencode/skills/route-b/SKILL.md",
        "content": "---\nname: route-b\ndescription: Use for route B.\n---\nRoute B details.",
    }
    combined = combine_reusable_outputs(
        plan={
            "groups": [
                {"id": "one", "experience_ids": ["exp-a"]},
                {"id": "two", "experience_ids": ["exp-b"]},
            ]
        },
        outputs=[
            ("one", {"candidates": [first]}),
            ("two", {"candidates": [second]}),
        ],
    )

    assert [item["id"] for item in combined["candidates"]] == [
        "reusable-one-candidate-a",
        "reusable-two-route-b",
    ]
    first_manifest = combined["candidates"][0]["manifest_delta"]
    second_manifest = combined["candidates"][1]["manifest_delta"]
    assert first_manifest["files"][0]["path"] == (
        ".opencode/skills/one-candidate-a-bounded-route/SKILL.md"
    )
    assert second_manifest["files"][0]["path"] == (
        ".opencode/skills/two-route-b-route-b/SKILL.md"
    )
    assert "Apply the bounded route" in first_manifest["files"][0]["content"]
    assert "Route B details" in second_manifest["files"][0]["content"]
    validate_analyzer_output(
        combined,
        side="reusable",
        experience_ids=("exp-a", "exp-b"),
        channel_ids={"skills"},
    )


def test_adjustment_partitioning_bounds_group_size_and_preserves_every_experience():
    experiences = [{"id": f"exp-{index}"} for index in range(15)]

    groups = partition_adjustment_experiences(experiences)

    assert len(groups) == 4
    assert max(len(items) for _, items in groups) == 4
    assert {
        str(item["id"]) for _, items in groups for item in items
    } == {str(item["id"]) for item in experiences}


def test_adjustment_partition_merge_namespaces_ids_and_global_priorities():
    def output(experience_id):
        candidate = {
            "id": "candidate-a",
            "priority": 1,
            "objective": "Repair one observable failure.",
            "observed_terminal_failure": "The final result shape mismatches.",
            "causal_hypothesis": "The agent skips a shape check.",
            "intervention_point": "instructions_rules",
            "expected_runtime_event": "The agent checks the result shape.",
            "falsifying_observation": "The check occurs but the mismatch remains.",
            "channel_plan": [
                {
                    "channel_id": "instructions_rules",
                    "operation": "append",
                    "experience_ids": [experience_id],
                    "rationale": "Visible before final SQL construction.",
                }
            ],
            "validation": {"local_behavior_checks": ["Checks result shape."]},
        }
        return {
            "coverage": {"experience_ids": [experience_id]},
            "problems": [
                {
                    "id": "problem-a",
                    "priority": 1,
                    "summary": "Wrong result shape.",
                    "experience_ids": [experience_id],
                    "evidence_refs": [f"ev-{experience_id}"],
                    "channel_hypotheses": [
                        {"channel_id": "instructions_rules", "reason": "visible"}
                    ],
                    "modification_direction": "Add a bounded shape check.",
                    "diagnostic_rollout_needed": True,
                    "local_success_criteria": ["The result shape matches."],
                    "candidate_id": "candidate-a",
                }
            ],
            "candidates": [candidate],
        }

    combined = combine_adjustment_outputs(
        experience_ids=("exp-a", "exp-b"),
        outputs=(
            ("adjustment-01", output("exp-a")),
            ("adjustment-02", output("exp-b")),
        ),
    )

    assert [item["id"] for item in combined["candidates"]] == [
        "adjustment-01-candidate-a",
        "adjustment-02-candidate-a",
    ]
    assert [item["priority"] for item in combined["problems"]] == [1, 2]
    validate_analyzer_output(
        combined,
        side="adjustment",
        experience_ids=("exp-a", "exp-b"),
        channel_ids={"instructions_rules"},
    )


def test_reusable_candidates_in_the_same_planner_group_remain_atomic():
    first = _candidate()
    second = _candidate()
    second["id"] = "route-b"
    second["channel_plan"][0]["experience_ids"] = ["exp-b"]
    second["channel_plan"][0]["preserve_experience_ids"] = []
    second["manifest_delta"]["files"][0] = {
        "path": ".opencode/skills/route-b/SKILL.md",
        "content": "---\nname: route-b\ndescription: Use for route B.\n---\nRoute B details.",
    }
    second["validation"]["no_regression_experience_ids"] = []

    combined = combine_reusable_outputs(
        plan={"groups": [{"id": "orders", "experience_ids": ["exp-a", "exp-b"]}]},
        outputs=[("orders", {"candidates": [first, second]})],
    )

    assert [item["id"] for item in combined["candidates"]] == [
        "reusable-orders-candidate-a",
        "reusable-orders-route-b",
    ]
    assert [
        sorted(
            {
                experience_id
                for plan in item["channel_plan"]
                for experience_id in plan["experience_ids"]
            }
        )
        for item in combined["candidates"]
    ] == [["exp-a"], ["exp-b"]]


def test_adjustment_candidates_cannot_bundle_independent_problems():
    candidate = {
        "id": "combined-fix",
        "objective": "Fix two unrelated failures.",
        "observed_terminal_failure": "Two unrelated terminal failures were observed.",
        "causal_hypothesis": "One global rule could affect both failures.",
        "intervention_point": "instructions_rules",
        "expected_runtime_event": "Both target behaviors change.",
        "falsifying_observation": "Only one or neither behavior changes.",
        "channel_plan": [
            {
                "channel_id": "instructions_rules",
                "operation": "append",
                "experience_ids": ["exp-a", "exp-b"],
                "rationale": "Both are startup-visible.",
            }
        ],
        "manifest_delta": {"instructions": ["Apply both unrelated rules."]},
        "validation": {"local_behavior_checks": ["Both behaviors recover."]},
    }
    problems = [
        {
            "id": problem_id,
            "priority": priority,
            "summary": summary,
            "experience_ids": [experience_id],
            "evidence_refs": [evidence_ref],
            "channel_hypotheses": [
                {"channel_id": "instructions_rules", "reason": "startup-visible"}
            ],
            "modification_direction": "Add one bounded rule.",
            "diagnostic_rollout_needed": True,
            "local_success_criteria": ["The bounded behavior recovers."],
            "candidate_id": "combined-fix",
        }
        for priority, problem_id, summary, experience_id, evidence_ref in (
            (1, "confirmation", "Execute after confirmation.", "exp-a", "ev-a"),
            (2, "retrieval", "Use the matching policy source.", "exp-b", "ev-b"),
        )
    ]

    with pytest.raises(ValueError, match="one atomic problem"):
        validate_analyzer_output(
            {
                "coverage": {"experience_ids": ["exp-a", "exp-b"]},
                "problems": problems,
                "candidates": [candidate],
            },
            side="adjustment",
            experience_ids=("exp-a", "exp-b"),
            channel_ids={"instructions_rules"},
        )


def test_diagnostic_only_adjustment_problem_can_have_no_channel_hypothesis():
    validate_analyzer_output(
        {
            "coverage": {"experience_ids": ["exp-a"]},
            "problems": [
                {
                    "id": "unattributed-mismatch",
                    "priority": 1,
                    "summary": "The visible behavior does not explain the mismatch.",
                    "experience_ids": ["exp-a"],
                    "evidence_refs": ["ev-a"],
                    "channel_hypotheses": [],
                    "modification_direction": "Diagnose the hidden mismatch before editing.",
                    "diagnostic_rollout_needed": True,
                    "local_success_criteria": ["The mismatch cause is identified."],
                    "candidate_id": "",
                }
            ],
            "candidates": [],
        },
        side="adjustment",
        experience_ids=("exp-a",),
        channel_ids={"instructions_rules"},
    )


def test_actionable_adjustment_problem_requires_a_channel_hypothesis():
    candidate = _candidate()
    candidate.update(
        {
            "observed_terminal_failure": "The final result shape mismatches.",
            "causal_hypothesis": "The agent skips a shape check.",
            "intervention_point": "instructions_rules",
            "expected_runtime_event": "The agent checks the result shape.",
            "falsifying_observation": "The check occurs but the mismatch remains.",
        }
    )
    with pytest.raises(
        ValueError, match="actionable adjustment problem requires channel hypotheses"
    ):
        validate_analyzer_output(
            {
                "coverage": {"experience_ids": ["exp-a"]},
                "problems": [
                    {
                        "id": "shape-mismatch",
                        "priority": 1,
                        "summary": "The final result shape mismatches.",
                        "experience_ids": ["exp-a"],
                        "evidence_refs": ["ev-a"],
                        "channel_hypotheses": [],
                        "modification_direction": "Add a bounded shape check.",
                        "diagnostic_rollout_needed": True,
                        "local_success_criteria": ["The result shape matches."],
                        "candidate_id": "candidate-a",
                    }
                ],
                "candidates": [candidate],
            },
            side="adjustment",
            experience_ids=("exp-a",),
            channel_ids={"instructions_rules"},
        )


def _candidate():
    return {
        "id": "candidate-a",
        "objective": "Preserve a detailed route.",
        "channel_plan": [
            {
                "channel_id": "skills",
                "operation": "add procedure",
                "experience_ids": ["exp-a"],
                "preserve_experience_ids": ["exp-b"],
                "rationale": "On-demand detail.",
            }
        ],
        "manifest_delta": {
            "config_patch": {"tools.skill": True},
            "files": [
                {
                    "path": ".opencode/skills/bounded-route/SKILL.md",
                    "content": (
                        "---\nname: bounded-route\n"
                        "description: Use when the bounded route applies.\n---\n\n"
                        "Apply the bounded route and preserve its branches.\n"
                    ),
                }
            ],
        },
        "validation": {
            "no_regression_experience_ids": ["exp-b"],
            "local_behavior_checks": ["The route remains available."],
        },
    }


def test_candidate_without_manifest_delta_survives_canonicalization_for_editor():
    candidate = _candidate()
    candidate.pop("manifest_delta")
    output = {
        "coverage": {"experience_ids": ["exp-a", "exp-b"]},
        "candidates": [candidate],
    }

    canonicalize_analyzer_output(
        output,
        harness_query={"harness": "opencode"},
    )
    _validate_candidate(
        output["candidates"][0],
        experience_ids={"exp-a", "exp-b"},
        channel_ids={"skills"},
    )

    assert output["candidates"][0]["channel_plan"][0]["channel_id"] == "skills"
    assert output["candidates"][0]["manifest_delta"] == {}


def test_adjustment_candidate_requires_falsifiable_causal_contract():
    candidate = _candidate()
    candidate.pop("manifest_delta")

    with pytest.raises(ValueError, match="causal contract"):
        _validate_candidate(
            candidate,
            experience_ids={"exp-a", "exp-b"},
            channel_ids={"skills"},
            require_causal_contract=True,
        )

    candidate.update(
        {
            "observed_terminal_failure": "The final query returns the wrong shape.",
            "causal_hypothesis": "The agent does not inspect result shape before submission.",
            "intervention_point": "skills",
            "expected_runtime_event": "The agent executes and compares a shape check.",
            "falsifying_observation": "The shape check occurs but the result still mismatches.",
        }
    )
    _validate_candidate(
        candidate,
        experience_ids={"exp-a", "exp-b"},
        channel_ids={"skills"},
        require_causal_contract=True,
    )


def test_analyzer_canonicalization_restores_unique_truncated_experience_id():
    full_id = "experience-count-threshold-mismatch-between-question-and-evidence"
    truncated = "experience-count-threshold-mismatch"
    candidate = _candidate()
    candidate["channel_plan"][0]["experience_ids"] = [truncated]
    output = {
        "coverage": {"experience_ids": [truncated, "experience-other"]},
        "problems": [
            {
                "id": "problem",
                "summary": "summary",
                "experience_ids": [truncated],
                "evidence_refs": ["ev"],
                "channel_hypotheses": [{"channel_id": "skills"}],
                "modification_direction": "direction",
                "local_success_criteria": ["check"],
            }
        ],
        "candidates": [candidate],
    }

    normalized = canonicalize_analyzer_output(
        output,
        expected_experience_ids=(full_id, "experience-other"),
    )

    assert set(normalized["coverage"]["experience_ids"]) == {
        full_id,
        "experience-other",
    }
    assert normalized["problems"][0]["experience_ids"] == [full_id]
    assert normalized["candidates"][0]["channel_plan"][0]["experience_ids"] == [full_id]


def test_reusable_analyzer_requires_full_coverage_and_materializable_candidate():
    candidate = _candidate()
    candidate["channel_plan"][0]["experience_ids"] = ["exp-a", "exp-b"]
    validate_analyzer_output(
        {
            "coverage": {
                "experience_ids": ["exp-a", "exp-b"],
                "public_environment_reviewed": True,
            },
            "candidates": [candidate],
        },
        side="reusable",
        experience_ids=("exp-a", "exp-b"),
        channel_ids={"skills"},
    )


def test_adjustment_analyzer_cannot_choose_rollout_tasks():
    output = {
        "coverage": {"experience_ids": ["exp-a"]},
        "problems": [
            {
                "id": "problem-a",
                "priority": 1,
                "summary": "Missing execution after confirmation.",
                "experience_ids": ["exp-a"],
                "evidence_refs": ["ev-a"],
                "channel_hypotheses": [
                    {"channel_id": "instructions_rules", "reason": "global"}
                ],
                "modification_direction": "Make confirmed plans executable.",
                "diagnostic_rollout_needed": True,
                "local_success_criteria": ["Tool call follows confirmation."],
                "rollout_task_ids": ["0", "1", "2", "3", "4"],
            }
        ],
        "candidates": [],
    }
    with pytest.raises(ValueError, match="must not select"):
        validate_analyzer_output(
            output,
            side="adjustment",
            experience_ids=("exp-a",),
            channel_ids={"instructions_rules"},
        )


def test_analyzer_allows_multiple_candidates_across_channels():
    second = _candidate()
    second["id"] = "candidate-b"
    second["channel_plan"][0]["channel_id"] = "instructions_rules"
    second["channel_plan"][0]["experience_ids"] = ["exp-b"]
    second["manifest_delta"] = {"instructions": ["Use the bounded route."]}

    validate_analyzer_output(
        {
            "coverage": {
                "experience_ids": ["exp-a", "exp-b"],
                "public_environment_reviewed": True,
            },
            "candidates": [_candidate(), second],
        },
        side="reusable",
        experience_ids=("exp-a", "exp-b"),
        channel_ids={"skills", "instructions_rules"},
    )


def test_reusable_analyzer_requires_every_experience_in_a_compilation_batch():
    output = {
        "coverage": {
            "experience_ids": ["exp-a", "exp-b"],
            "public_environment_reviewed": True,
        },
        "candidates": [_candidate()],
    }

    with pytest.raises(ValueError, match="outside compilation batches"):
        validate_analyzer_output(
            output,
            side="reusable",
            experience_ids=("exp-a", "exp-b"),
            channel_ids={"skills"},
        )


def test_reusable_candidate_can_materialize_complementary_files_for_one_behavior():
    candidate = _candidate()
    candidate["channel_plan"][0]["experience_ids"] = ["exp-a", "exp-b"]
    candidate["manifest_delta"]["files"].append(
        {
            "path": ".opencode/skills/bounded-route-reference/SKILL.md",
            "content": (
                "---\nname: bounded-route-reference\n"
                "description: Reference checks for the bounded route.\n---\n"
                "Apply the reference checks needed by the same bounded route."
            ),
        }
    )
    output = {
        "coverage": {
            "experience_ids": ["exp-a", "exp-b"],
            "public_environment_reviewed": True,
        },
        "candidates": [candidate],
    }

    validate_analyzer_output(
        output,
        side="reusable",
        experience_ids=("exp-a", "exp-b"),
        channel_ids={"skills"},
    )


def test_analyzer_allows_complementary_channels_for_one_behavior():
    candidate = _candidate()
    candidate["channel_plan"][0]["experience_ids"] = ["exp-a", "exp-b"]
    candidate["channel_plan"].append(
        {
            "channel_id": "tool_description",
            "operation": "clarify execution point",
            "experience_ids": ["exp-a"],
            "rationale": "The skill carries the SOP while the tool schema marks the call boundary.",
        }
    )
    candidate["manifest_delta"]["tool_desc_patches"] = {
        "modify_pending_order_items": {
            "desc": "Use after the confirmed item plan is complete."
        }
    }

    validate_analyzer_output(
        {
            "coverage": {
                "experience_ids": ["exp-a", "exp-b"],
                "public_environment_reviewed": True,
            },
            "candidates": [candidate],
        },
        side="reusable",
        experience_ids=("exp-a", "exp-b"),
        channel_ids={"skills", "tool_description"},
    )


def test_analyzer_accepts_mcp_editable_point_as_materialized_base_channel():
    candidate = _candidate()
    candidate["channel_plan"] = [
        {
            "channel_id": "mcp_tool_parameter_description",
            "operation": "clarify argument",
            "experience_ids": ["exp-a"],
            "rationale": "The MCP parameter needs local guidance.",
        }
    ]
    candidate["manifest_delta"] = {
        "tool_desc_patches": {
            "modify_pending_order_items": {
                "params": {"item_ids": "All confirmed item IDs in positional order."}
            }
        }
    }
    candidate["validation"]["no_regression_experience_ids"] = []

    validate_analyzer_output(
        {
            "coverage": {
                "experience_ids": ["exp-a"],
                "public_environment_reviewed": True,
            },
            "candidates": [candidate],
        },
        side="reusable",
        experience_ids=("exp-a",),
        channel_ids={"mcp_tool_parameter_description"},
    )


def test_analyzer_canonicalizes_mcp_channel_shorthand_when_discovered():
    candidate = _candidate()
    candidate["channel_plan"] = [
        {
            "channel_id": "tool_parameter_description",
            "operation": "clarify SQL argument",
            "experience_ids": ["exp-a"],
            "rationale": "The parameter needs point-of-use guidance.",
        }
    ]
    candidate.pop("manifest_delta")
    output = {
        "coverage": {
            "experience_ids": ["exp-a"],
            "public_environment_reviewed": True,
        },
        "candidates": [candidate],
    }

    canonicalize_analyzer_output(
        output,
        harness_query={
            "harness": "opencode",
            "modifiable_modules": [],
            "mcp_editable_points": [
                {
                    "id": "mcp_tool_parameter_description",
                    "status": "modifiable",
                    "operation": {"kind": "tool_schema_patch"},
                }
            ],
        },
    )

    assert output["candidates"][0]["channel_plan"][0]["channel_id"] == (
        "mcp_tool_parameter_description"
    )


def test_analyzer_rejects_channel_label_that_is_not_materialized():
    candidate = _candidate()
    candidate["manifest_delta"] = {"instructions": ["This is not a skill."]}

    with pytest.raises(ValueError, match="does not match"):
        validate_analyzer_output(
            {
                "coverage": {
                    "experience_ids": ["exp-a", "exp-b"],
                    "public_environment_reviewed": True,
                },
                "candidates": [candidate],
            },
            side="reusable",
            experience_ids=("exp-a", "exp-b"),
            channel_ids={"skills"},
        )


def test_analyzer_canonicalizes_materialization_syntax_without_rewriting_content():
    output = {
        "coverage": {
            "experience_ids": ["exp-a", "exp-b"],
            "public_environment_reviewed": True,
        },
        "candidates": [_candidate()],
    }
    candidate = output["candidates"][0]
    candidate["channel_plan"][0]["channel_id"] = "skill"
    candidate["channel_plan"][0]["experience_ids"] = ["exp-a", "exp-b"]
    candidate["manifest_delta"]["config_patch"] = {
        "tools": {"skill": {"enabled": True}},
        "permission": {"skill": True},
    }
    candidate["manifest_delta"]["files"][0]["content"] = candidate["manifest_delta"][
        "files"
    ][0]["content"].replace("name: bounded-route", "name: Bounded Route")

    canonicalize_analyzer_output(output)
    validate_analyzer_output(
        output,
        side="reusable",
        experience_ids=("exp-a", "exp-b"),
        channel_ids={"skills"},
    )

    delta = output["candidates"][0]["manifest_delta"]
    assert delta["config_patch"] == {"tools.skill": True}
    assert output["candidates"][0]["channel_plan"][0]["channel_id"] == "skills"


def test_analyzer_canonicalizes_legacy_instruction_and_parameter_patch_shapes():
    candidate = _candidate()
    candidate["channel_plan"] = [
        {
            "channel_id": "skills",
            "operation": "add procedure",
            "experience_ids": ["exp-a"],
            "rationale": "Keep the detailed procedure.",
        }
    ]
    candidate["manifest_delta"].update(
        {
            "instructions_rules": {"diff": "Execute after explicit confirmation."},
            "tool_param_patches": {
                "modify_pending_order_items": {
                    "params": {"item_ids": "All confirmed item IDs."}
                }
            },
        }
    )
    output = {
        "coverage": {
            "experience_ids": ["exp-a"],
            "public_environment_reviewed": True,
        },
        "candidates": [candidate],
    }

    canonicalize_analyzer_output(output)

    delta = output["candidates"][0]["manifest_delta"]
    assert delta["instructions"] == ["Execute after explicit confirmation."]
    assert delta["tool_desc_patches"] == {
        "modify_pending_order_items": {
            "params": {"item_ids": "All confirmed item IDs."}
        }
    }
    assert {item["channel_id"] for item in output["candidates"][0]["channel_plan"]} == {
        "skills",
        "instructions_rules",
        "tool_parameter_description",
    }
    assert "name: bounded-route" in delta["files"][0]["content"]


def test_adjustment_canonicalizer_requests_diagnosis_and_materializes_instruction():
    output = {
        "coverage": {"experience_ids": ["exp-a"]},
        "problems": [
            {
                "id": "problem-a",
                "priority": 1,
                "summary": "Execution stalls after confirmation.",
                "experience_ids": ["exp-a"],
                "evidence_refs": ["ev-a"],
                "channel_hypotheses": [
                    {"channel_id": "instructions_rules", "reason": "global"}
                ],
                "modification_direction": "Execute after confirmation.",
                "diagnostic_rollout_needed": False,
                "local_success_criteria": ["The action tool is called."],
                "candidate_id": "candidate-a",
            }
        ],
        "candidates": [
                {
                    "id": "candidate-a",
                    "objective": "Execute confirmed plans.",
                    "observed_terminal_failure": "Execution stalls after confirmation.",
                    "causal_hypothesis": "The confirmation boundary is not actionable.",
                    "intervention_point": "instructions_rules",
                    "expected_runtime_event": "The action tool follows confirmation.",
                    "falsifying_observation": "The rule is visible but no action follows.",
                "channel_plan": [
                    {
                        "channel_id": "instructions_rules",
                        "operation": "append",
                        "experience_ids": ["exp-a"],
                        "rationale": "Universal confirmation boundary.",
                    }
                ],
                "manifest_delta": {
                    "instructions_rules": {"append": "Execute the confirmed plan."}
                },
                "validation": {"local_behavior_checks": ["Tool follows confirmation."]},
            }
        ],
    }

    canonicalize_analyzer_output(output)
    validate_analyzer_output(
        output,
        side="adjustment",
        experience_ids=("exp-a",),
        channel_ids={"instructions_rules"},
    )

    assert output["problems"][0]["diagnostic_rollout_needed"] is True
    assert output["candidates"][0]["manifest_delta"] == {
        "instructions": ["Execute the confirmed plan."]
    }


def test_adjustment_canonicalizer_drops_non_actionable_problem_notes():
    output = {
        "coverage": {"experience_ids": ["exp-a", "exp-b"]},
        "problems": [
            {
                "id": "problem-a",
                "priority": 1,
                "summary": "Execution stalls after confirmation.",
                "experience_ids": ["exp-a"],
                "evidence_refs": ["ev-a"],
                "channel_hypotheses": [
                    {"channel_id": "instructions_rules", "reason": "global"}
                ],
                "modification_direction": "Execute after confirmation.",
                "diagnostic_rollout_needed": True,
                "local_success_criteria": ["The action tool is called."],
                "candidate_id": "candidate-a",
            },
            {
                "id": "capability-gap",
                "priority": 2,
                "summary": "No available tool can add a payment method.",
                "experience_ids": ["exp-b"],
                "evidence_refs": ["ev-b"],
                "channel_hypotheses": [
                    {"channel_id": "instructions_rules", "reason": "uncertain"}
                ],
                "modification_direction": "No concrete harness change identified.",
                "diagnostic_rollout_needed": True,
                "local_success_criteria": [],
                "candidate_id": "",
            },
        ],
        "candidates": [
                {
                    "id": "candidate-a",
                    "objective": "Execute confirmed plans.",
                    "observed_terminal_failure": "Execution stalls after confirmation.",
                    "causal_hypothesis": "The confirmation boundary is not actionable.",
                    "intervention_point": "instructions_rules",
                    "expected_runtime_event": "The action tool follows confirmation.",
                    "falsifying_observation": "The rule is visible but no action follows.",
                "channel_plan": [
                    {
                        "channel_id": "instructions_rules",
                        "operation": "append",
                        "experience_ids": ["exp-a"],
                        "rationale": "Universal confirmation boundary.",
                    }
                ],
                "manifest_delta": {"instructions": ["Execute the confirmed plan."]},
                "validation": {"local_behavior_checks": ["Tool follows confirmation."]},
            }
        ],
    }

    canonicalize_analyzer_output(output)
    validate_analyzer_output(
        output,
        side="adjustment",
        experience_ids=("exp-a", "exp-b"),
        channel_ids={"instructions_rules"},
    )

    assert [problem["id"] for problem in output["problems"]] == ["problem-a"]


def test_canonicalizer_clamps_candidate_plan_experience_refs_to_coverage():
    output = {
        "coverage": {
            "experience_ids": ["partial-return"],
            "public_environment_reviewed": True,
        },
        "candidates": [
            {
                "id": "return-batch",
                "objective": "Preserve partial return procedure.",
                "channel_plan": [
                    {
                        "channel_id": "skill",
                        "operation": "add",
                        "experience_ids": [
                            "partial-return",
                            "partial-return-typo",
                        ],
                        "rationale": "Specific return procedure.",
                    }
                ],
                "manifest_delta": {
                    "files": [
                        {
                            "path": ".opencode/skills/partial-return/SKILL.md",
                            "content": (
                                "---\n"
                                "name: partial-return\n"
                                "description: Return a subset of items.\n"
                                "---\n"
                                "Confirm item IDs, then call return_delivered_order_items.\n"
                            ),
                        }
                    ]
                },
                "validation": {"local_behavior_checks": ["Skill remains specific."]},
            }
        ],
    }

    canonicalize_analyzer_output(output)
    validate_analyzer_output(
        output,
        side="reusable",
        experience_ids=("partial-return",),
        channel_ids={"skills"},
    )

    assert output["candidates"][0]["channel_plan"][0]["channel_id"] == "skills"
    assert output["candidates"][0]["channel_plan"][0]["experience_ids"] == [
        "partial-return"
    ]


def test_experience_dispositions_are_derived_from_candidate_coverage():
    dispositions = build_experience_dispositions(
        experience={
            "reusable": [{"id": "exp-a"}, {"id": "exp-b"}],
            "needs_adjustment": [{"id": "exp-c"}],
        },
        reusable={"candidates": [_candidate()]},
        adjustment={"candidates": []},
    )

    by_id = {item["experience_id"]: item for item in dispositions["items"]}
    assert by_id["exp-a"]["status"] == "materialized"
    assert by_id["exp-b"]["status"] == "deferred"
    assert by_id["exp-c"]["status"] == "deferred"


def test_post_reusable_only_counts_attributable_channel_regression():
    output = {
        "coverage": {
            "baseline_experience_ids": ["base"],
            "comparison_experience_ids": ["new"],
            "task_ids": ["0", "1"],
            "channel_usage_reviewed": True,
        },
        "preservation": {
            "attributable_regressions": [
                {
                    "task_id": "1",
                    "evidence_refs": ["ev1"],
                    "channel_ids": ["instructions_rules"],
                    "reason": "The new global rule caused the visible behavior change.",
                }
            ],
            "preserved_task_ids": ["0"],
            "candidate_recommendation": "reject",
            "rationale": "One attributable regression remains.",
        },
    }
    validate_post_analyzer_output(
        output,
        side="reusable",
        baseline_ids=("base",),
        comparison_ids=("new",),
        task_statuses={"0": "recovered", "1": "regressed"},
        changed_channels={"instructions_rules"},
    )


def test_post_reusable_allows_branch_regression_inside_stable_success():
    output = {
        "coverage": {
            "baseline_experience_ids": ["base"],
            "comparison_experience_ids": ["new"],
            "task_ids": ["91"],
            "channel_usage_reviewed": True,
        },
        "preservation": {
            "attributable_regressions": [
                {
                    "task_id": "91",
                    "evidence_refs": ["baseline", "candidate"],
                    "channel_ids": ["skills"],
                    "reason": "A consistently completed baseline branch became partial.",
                }
            ],
            "preserved_task_ids": [],
            "candidate_recommendation": "reject",
            "rationale": "The candidate lost one previously consistent branch.",
        },
    }

    validate_post_analyzer_output(
        output,
        side="reusable",
        baseline_ids={"base"},
        comparison_ids={"new"},
        task_statuses={"91": "stable_success"},
        changed_channels={"skills"},
    )


def test_post_adjustment_requires_every_task_and_exact_status():
    output = {
        "coverage": {
            "baseline_experience_ids": ["base"],
            "comparison_experience_ids": ["new"],
            "task_ids": ["0"],
            "channel_usage_reviewed": True,
        },
        "primary_problem": {
            "summary": "Confirmation behavior improved.",
            "task_assessments": [
                {
                    "task_id": "0",
                    "status": "recovered",
                    "relation": "attributed",
                    "evidence_refs": ["ev0"],
                    "reason": "The changed instruction matches the visible transition.",
                }
            ],
            "channel_attribution": {
                "relation": "attributed",
                "channel_ids": ["instructions_rules"],
                "reason": "Repeated set-level recovery follows the changed instruction.",
            },
            "local_recovery": "The agent now executes after confirmation.",
            "recommendation": "accept",
            "further_rollout_needed": False,
        },
    }
    validate_post_analyzer_output(
        output,
        side="adjustment",
        baseline_ids=("base",),
        comparison_ids=("new",),
        task_statuses={"0": "recovered"},
        changed_channels={"instructions_rules"},
    )


def test_post_adjustment_canonicalizes_task_statuses_from_comparison():
    output = {
        "coverage": {
            "baseline_experience_ids": ["wrong"],
            "comparison_experience_ids": ["wrong"],
            "task_ids": ["0"],
            "channel_usage_reviewed": False,
        },
        "primary_problem": {
            "summary": "Confirmation behavior changed.",
            "task_assessments": [
                {
                    "task_id": "0",
                    "status": "improved",
                    "relation": "possibly_related",
                    "evidence_refs": ["ev0"],
                    "reason": "The candidate changed the observed path.",
                }
            ],
            "channel_attribution": {
                "relation": "partially_attributed",
                "channel_ids": ["instructions_rules", "unrelated"],
                "reason": "Only the changed instruction can explain the shift.",
            },
            "local_recovery": "One branch improved.",
            "recommendation": "refine",
            "further_rollout_needed": True,
        },
    }

    normalized = canonicalize_post_analyzer_output(
        output,
        side="adjustment",
        baseline_ids=("base",),
        comparison_ids=("new",),
        task_statuses={"0": "mixed"},
        changed_channels={"instructions_rules"},
    )

    assert normalized["primary_problem"]["task_assessments"][0]["status"] == "mixed"
    assert normalized["primary_problem"]["channel_attribution"]["channel_ids"] == [
        "instructions_rules"
    ]
    validate_post_analyzer_output(
        normalized,
        side="adjustment",
        baseline_ids=("base",),
        comparison_ids=("new",),
        task_statuses={"0": "mixed"},
        changed_channels={"instructions_rules"},
    )


def test_post_adjustment_fallback_preserves_exact_measured_statuses():
    fallback = conservative_post_analyzer_fallback(
        side="adjustment",
        baseline_ids=("base",),
        comparison_ids=("comparison",),
        task_statuses={"0": "mixed"},
        changed_channels=("instructions_rules",),
        task_outcomes={"0": {"candidate_pass_count": 0}},
        task_comparisons=[
            {"task_id": "0", "baseline_refs": ["base-ref"], "candidate_refs": ["candidate-ref"]}
        ],
        failure="malformed_output",
    )

    validate_post_analyzer_output(
        fallback,
        side="adjustment",
        baseline_ids=("base",),
        comparison_ids=("comparison",),
        task_statuses={"0": "mixed"},
        changed_channels={"instructions_rules"},
        task_outcomes={"0": {"candidate_pass_count": 0}},
    )
    assessment = fallback["primary_problem"]["task_assessments"][0]
    assert assessment["relation"] == "unresolved"
    assert assessment["evidence_refs"] == ["candidate-ref", "base-ref"]


def test_post_candidate_context_preserves_main_validation_objective():
    context = _post_candidate_context(
        {
            "harness_version": "candidate-01",
            "selected_candidate_side": "reusable",
            "candidate": {
                "parent_version": "accepted-v1",
                "source_candidate_ids": ["user-identification-fallback"],
                "channel_diffs": [{"channel_id": "instructions_rules"}],
                "manifest_delta": {
                    "tool_desc_patches": {
                        "lookup": {"desc": "Use the bounded fallback."}
                    }
                },
                "workspace_delta": {
                    "files": [
                        {
                            "scope": "project",
                            "path": "AGENTS.md",
                            "change": "added",
                            "content": "Use the bounded fallback.\n",
                            "executable": False,
                        }
                    ]
                },
                "workspace_diff": [{"scope": "project", "path": "AGENTS.md"}],
                "editor_summary": {"rationale": "Keep the rule visible."},
            },
            "rollout_request": {
                "task_ids": ["1", "2"],
                "local_success_criteria": ["Preserve name/zip lookup."],
                "rationale": "Validate a reusable lookup route without regression.",
            },
        }
    )

    assert context["selected_candidate_side"] == "reusable"
    assert context["parent_version"] == "accepted-v1"
    assert context["source_candidate_ids"] == ["user-identification-fallback"]
    assert context["manifest_delta"]["tool_desc_patches"]["lookup"]["desc"] == (
        "Use the bounded fallback."
    )
    assert context["workspace_delta"]["files"][0]["content"] == (
        "Use the bounded fallback.\n"
    )
    assert context["editor_summary"] == {"rationale": "Keep the rule visible."}
    assert context["rollout_request"] == {
        "task_ids": ["1", "2"],
        "local_success_criteria": ["Preserve name/zip lookup."],
        "rationale": "Validate a reusable lookup route without regression.",
    }


def test_rollout_channel_usage_keeps_only_compact_runtime_signals(tmp_path):
    trajectory = tmp_path / "trial.jsonl"
    trajectory.write_text(
        json.dumps(
            {
                "trial": 0,
                "model_context": {
                    "system_prompt": "large prompt is not forwarded",
                    "skills_available": [{"name": "route", "description": "bounded"}],
                    "skills_invoked": [{"name": "route", "n_calls": 1}],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    rollout = tmp_path / "rollout.json"
    rollout.write_text(
        json.dumps({"per_task": {"7": {"trajectory_paths": [str(trajectory)]}}}),
        encoding="utf-8",
    )

    decision = {
        "candidate": {
            "manifest_delta": {},
            "workspace_delta": {
                "files": [
                    {
                        "scope": "project",
                        "path": ".opencode/skills/route/SKILL.md",
                        "change": "added",
                        "content": "body",
                        "executable": False,
                    }
                ]
            },
        }
    }
    assert _rollout_channel_usage(rollout, decision) == [
        {
            "task_id": "7",
            "trial": 0,
            "on_demand": [
                {
                    "channel": "skills",
                    "artifact": "route",
                    "available": True,
                    "invocations": 1,
                }
            ],
        }
    ]


def test_candidate_must_satisfy_harness_query_operation_contract():
    candidate = {
        "id": "grounded-instruction",
        "objective": "Compile one bounded rule.",
        "channel_plan": [
            {
                "channel_id": "instructions_rules",
                "operation": "add one bounded instruction",
                "experience_ids": ["exp-a"],
                "rationale": "Directly represents the evidence.",
            }
        ],
        "manifest_delta": {"instructions": ["Use the bounded route."]},
        "validation": {"local_behavior_checks": ["Uses the bounded route."]},
    }
    contracts = {
        "instructions_rules": {
            "id": "instructions_rules",
            "status": "verified",
            "operation": {
                "kind": "prompt_content",
                "manifest_field": "instructions",
            },
        }
    }

    _validate_candidate(
        candidate,
        experience_ids={"exp-a"},
        channel_ids={"instructions_rules"},
        channel_contracts=contracts,
    )

    contracts["instructions_rules"]["operation"] = {
        "kind": "project_file",
        "path_pattern": "AGENTS.md",
    }
    with pytest.raises(ValueError, match="operation contract"):
        _validate_candidate(
            candidate,
            experience_ids={"exp-a"},
            channel_ids={"instructions_rules"},
            channel_contracts=contracts,
        )


@pytest.mark.parametrize(
    ("harness", "channel_id", "delta", "operation"),
    [
        (
            "pi",
            "project_instructions",
            {"files": [{"path": "AGENTS.md", "content": "Use the bounded route."}]},
            {"kind": "project_file", "path_pattern": "AGENTS.md"},
        ),
        (
            "codex",
            "developer_instructions",
            {
                "files": [
                    {
                        "path": ".codex/config.toml",
                        "content": 'developer_instructions = "Use the bounded route."\n',
                    }
                ]
            },
            {
                "kind": "workspace_config",
                "scope": "project",
                "path": ".codex/config.toml",
                "key": "developer_instructions",
            },
        ),
    ],
)
def test_non_opencode_candidate_uses_its_own_query_contract(
    harness, channel_id, delta, operation
):
    candidate = {
        "id": f"{harness}-candidate",
        "objective": "Compile one bounded rule.",
        "channel_plan": [
            {
                "channel_id": channel_id,
                "operation": "materialize the discovered channel",
                "experience_ids": ["exp-a"],
                "rationale": "Uses the harness-native channel.",
            }
        ],
        "manifest_delta": delta,
        "validation": {"local_behavior_checks": ["Uses the bounded route."]},
    }

    _validate_candidate(
        candidate,
        experience_ids={"exp-a"},
        channel_ids={channel_id},
        channel_contracts={
            channel_id: {
                "id": channel_id,
                "status": "verified",
                "operation": operation,
            }
        },
        harness=harness,
    )
