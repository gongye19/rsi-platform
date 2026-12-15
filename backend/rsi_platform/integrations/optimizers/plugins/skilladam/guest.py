"""Use the author SkillAdam runner with a business BenchmarkAdapter and ExecutionBackend."""

import json
import sys
from pathlib import Path
from types import ModuleType

sys.path.append(str(Path(__file__).parent))
from guest_wire import evaluate, request, run


def register_benchmark(manifest, stage0_context):
    from skilladam.benchmarks import registry

    # At this pin the runner has a public adapter protocol and a closed name registry.
    # Register the business resources in this process, leaving upstream files read-only.
    path = Path("/tmp/skilladam-profile")
    prompts = path / "prompts"
    prompts.mkdir(parents=True)
    for name, content in {
        "failure_types.md": "- **incorrect_outcome**: The business result missed one or more evaluation criteria.",
        "success_types.md": "- **correct_outcome**: The business result met the evaluation criteria.",
        "iteration_example.md": "For a failed case, derive a reusable instruction and emit a unified diff for the Skill.",
    }.items():
        (prompts / name).write_text(content, encoding="utf-8")
    module_name = f"skilladam.benchmarks.{manifest.name}.stage0"
    module = ModuleType(module_name)
    module.__file__ = str(path / "stage0.py")
    module.build_stage0_context = stage0_context
    sys.modules[module_name] = module
    registry._REGISTRATIONS[manifest.name] = registry.BenchmarkRegistration(manifest, implementation_task=0)


def train(start, _source):
    from skilladam.benchmarks.base import BenchmarkManifest
    from skilladam.core.acceptance_gate import AcceptanceGate, ImprovementRule
    from skilladam.core.feedback_loop import EditBudgetConfig, FeedbackLoopConfig
    from skilladam.core.stage0 import Stage0PromptContext
    from skilladam.execution.contracts import (
        BackendContext,
        GenerationResult,
        RawRollout,
        ToolCall,
    )
    from skilladam.methods.skilladam import SkillAdamRunConfig, SkillAdamRunner
    from skilladam.types import (
        BenchmarkCase,
        MetricResult,
        RolloutRequest,
        RolloutResult,
        UsageRecord,
    )

    slot, = start["seed_candidate"]
    manifest = BenchmarkManifest("rsi_http", "Remote business benchmark", "Platform-scored agent task",
                                 frozenset({"train", "validation", "test"}))

    def stage0_context(trajectory_count, benchmark_domain_info_md):
        return Stage0PromptContext(trajectory_count, benchmark_domain_info_md,
                                   "Run the business task with the supplied Skill.",
                                   "The platform grades each output on a scale from 0 to 1.",
                                   "Read the per-case score and the recorded task trace.")

    register_benchmark(manifest, stage0_context)
    cases = tuple(BenchmarkCase(key, start["case_inputs"][key], metadata={"split": split})
                  for split, keys in (("train", start["train"]), ("validation", start["val"])) for key in keys)

    class RemoteBenchmark:
        data_root = Path("/tmp")
        _gate = AcceptanceGate(improvements=(ImprovementRule("primary"),))

        def __init__(self):
            self.manifest = manifest

        def validate_dependencies(self):
            pass

        def load_cases(self, split):
            return tuple(case for case in cases if case.metadata["split"] == split)

        def build_rollout_request(self, case, *, method, split, skill, seed):
            return RolloutRequest(case, method, split, skill, seed)

        def parse_result(self, case, raw):
            evidence = "\n".join(json.dumps(dict(event), default=dict, ensure_ascii=False) for event in raw["trace"])
            notes = f"Recorded business events:\n{evidence}\nBenchmark: {raw['reason']}"
            return RolloutResult(case.case_id, raw["output"], ({"role": "assistant", "content": notes},),
                                 metadata={"score": raw["score"], "trace_digest": raw["trace_digest"]})

        def evaluate(self, result):
            score = result.metadata["score"]
            metrics = {"score": score}
            return MetricResult(score, metrics, {result.case_id: metrics})

        def gate(self, baseline, candidate):
            return self._gate.judge(baseline, candidate)

    class RemoteBackend:
        def execute_batch(self, execution):
            skill, = {rollout.skill for rollout in execution.requests}
            keys = [rollout.case.case_id for rollout in execution.requests]
            return tuple(RawRollout(row["case_id"], row) for row in evaluate({slot: skill}, keys))

        def generate(self, generation):
            tools = generation.metadata.get("tools")
            payload = {"messages": [dict(message) for message in generation.messages]}
            if tools:
                payload["tools"] = json.loads(json.dumps(tools, default=dict))
            response = request("chat", request=payload)
            message = response["choices"][0]["message"]
            calls = tuple(ToolCall(item["function"]["name"], json.loads(item["function"]["arguments"]))
                          for item in message.get("tool_calls") or ())
            usage = response.get("usage")
            usage_rows = (UsageRecord(input_tokens=usage.get("prompt_tokens"),
                                      output_tokens=usage.get("completion_tokens"),
                                      total_tokens=usage.get("total_tokens")),) if usage else ()
            return GenerationResult(message.get("content") or "", usage_rows, calls)

    params = start["parameters"]
    feedback = FeedbackLoopConfig(max_iterations=params["iterations"],
                                  edit_budget=EditBudgetConfig("score", v_max=1.0))
    config = SkillAdamRunConfig(manifest.name, "train", None, params["batch_size"], len(start["val"]), 1, feedback,
                                validation_split="validation", seed=params["seed"])
    context = BackendContext(benchmark=manifest.name, method="skilladam", model="rsi-broker",
                             reasoning_effort="medium", workers=1, seed=params["seed"])
    result = SkillAdamRunner(config=config, adapter=RemoteBenchmark(), backend=RemoteBackend(), context=context,
                             output_dir=Path("/tmp/skilladam-run")).run(cases=cases, initial_skill=start["seed_candidate"][slot])
    return {slot: result.final_skill}


if __name__ == "__main__":
    run(train)
