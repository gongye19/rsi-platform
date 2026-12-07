"""Exercise HarnessLens HTTP execution with a bounded deterministic proposal."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
checkout = ROOT.parents[2]
default_repo = checkout if (checkout / "harnesslens" / "__init__.py").is_file() else ROOT.parent.parent / "harnesslens"
REPO = Path(os.environ.get("HARNESSLENS_ROOT", default_repo)).resolve()
sys.path.insert(0, str(REPO))
os.environ["HAI_AGENT_CONFIG"] = str(Path(os.environ.get("DEMO_AGENT_CONFIG", ROOT / "agent.toml")).resolve())
os.environ.pop("HAI_BENCHMARK_SELECTION", None)

from harnesslens.benchmarks.jsonl_adapter import JsonlAdapter
from harnesslens.core.artifacts import write_json
from harnesslens.core.budget import CreationBudget
from harnesslens.evaluation.business_runtime import run_business_batch
from harnesslens.evaluation.rollout_bridge import CellHarnessRepository
from harnesslens.evolution.main_agent import MainAgentModule
from harnesslens.harnesses.business_agent import load_config
from harnesslens.harnesses.channel_preflight import ChannelPreflightError, validate_channel_preflight
from harnesslens.harnesses.native_candidate_runtime import attach_candidate_workspace

DESCRIPTOR = ROOT / "benchmark.toml"


def usd(cents):
    return f"USD {cents // 100}.{cents % 100:02d}"


def compare(parent, candidate):
    before = {tid: data["rewards"][0] for tid, data in parent.items()}
    after = {tid: data["rewards"][0] for tid, data in candidate.items()}
    if set(before) != set(after):
        raise ValueError("Comparison requires the same task IDs")
    improvements = [tid for tid in before if after[tid] > before[tid]]
    regressions = [tid for tid in before if after[tid] < before[tid]]
    return {"parent_passed": sum(before.values()), "candidate_passed": sum(after.values()),
            "tasks": len(before), "improved": improvements, "regressed": regressions,
            "passed": bool(improvements) and not regressions}


def identify_pattern(adapter, baseline):
    observed, controls = [], []
    for task_id, data in baseline.items():
        record = json.loads(Path(data["trajectory_paths"][0]).read_text())
        if record["scope"] != "TRAIN":
            raise ValueError("Proposal accepts TRAIN observations only")
        task = adapter.public_task(task_id)
        gross = task["quantity"] * task["unit_price_cents"]
        adjustment = task["adjustment_cents"]
        if adjustment and not record["reward"] and record["answer"] == usd(gross):
            observed.append({"task_id": task_id, "answer": record["answer"],
                             "adjustment_cents": adjustment, "trajectory": data["trajectory_paths"][0]})
        elif not adjustment and record["reward"]:
            controls.append(task_id)
    return observed, controls


def run(run_root):
    started = time.monotonic()
    adapter = JsonlAdapter(REPO, DESCRIPTOR)
    split = adapter.split()
    budget = CreationBudget(run_root / "creation_budget.json", total=20, baseline_used=0)
    repository = CellHarnessRepository(cell=adapter.cell, repo_root=REPO, run_id=run_root.name,
        evidence_root=run_root / "rollout_evidence", harness="opencode")
    summaries = {}
    # Keep each demo run in its own request identity space. Related parent and
    # candidate trials still share a slot and seed within the run.
    slot_base = int.from_bytes(hashlib.sha256(run_root.name.encode()).digest()[:8], "big") * 2

    def batch(label, version, scope, ids, slot=0):
        slot += slot_base
        output = run_root / "batches" / label
        summary_path = output / "summary.json"
        if summary_path.is_file():
            result = json.loads(summary_path.read_text())
        else:
            if scope == "TRAIN":
                reservation = budget.reserve_job(label, creation_count=len(ids), metadata={
                    "version": version, "task_ids": ids, "pairing_slot": slot})
                if reservation["status"] != "reserved":
                    raise RuntimeError(f"Incomplete TRAIN batch {label}; its evidence is retained")
                budget.mark_launched(label)
            manifest = attach_candidate_workspace(repository.read_candidate_snapshot(version),
                                                    repository.read_workspace_snapshot(version))
            result = run_business_batch(adapter=adapter, run_root=output, scope=scope, harness="opencode",
                harness_version=version, harness_manifest=manifest, task_repeats=dict.fromkeys(ids, 1),
                pairing_offsets=dict.fromkeys(ids, slot), max_concurrency=2)
            write_json(summary_path, result)
            if scope == "TRAIN":
                budget.settle_job(label, outcome="completed")
        summaries[label] = result["metrics"]
        metrics = result["metrics"]
        print(f"{scope} {label}: {int(metrics['trial_success_count'])}/{metrics['trial_count']}", flush=True)
        return result

    baseline = batch("baseline", "v0", "TRAIN", split.train)["per_task"]
    observations, controls = identify_pattern(adapter, baseline)
    write_json(run_root / "train-observations.json", {"adjustment_omissions": observations, "controls": controls})
    selected, history, disposition = "v0", [], {"status": "no_supported_proposal"}

    if len(observations) >= 2 and len(controls) >= 2:
        edit = {"scope": "project", "path": "AGENTS.md",
                "content": "# Invoice calculation\nCalculate gross as quantity times unit_price_cents. "
                           "Then subtract adjustment_cents from gross before returning net_cents.\n"}
        version = repository.materialize_workspace_candidate(base_version="v0", candidate_label="v1",
            workspace={"files": [edit]})
        targets = [row["task_id"] for row in observations]
        screen_ids = [*targets[::2], controls[0]]
        confirm_ids = [*targets[1::2], controls[1]]
        plan = {"harness_version": version,
                "candidate": {"id": "invoice-adjustment", "parent_version": "v0",
                              "channel_diffs": [{"channel_id": "instructions_rules"}],
                              "workspace_delta": {"files": [edit]}},
                "screen_ids": screen_ids, "confirmation_ids": confirm_ids,
                "deterministic_proposal": True}
        write_json(run_root / "proposal.json", plan)
        pilot = batch("preflight", version, "TRAIN", screen_ids[:1])
        try:
            validate_channel_preflight(decision=plan, rollout=pilot, output_path=run_root / "channel_preflight.json")
        except ChannelPreflightError:
            disposition = {"status": "preflight_rejected", "candidate": version}
        else:
            print("TRAIN channel_preflight: rule observed in actual OpenCode request", flush=True)
            candidate = pilot["per_task"] | batch("screen-rest", version, "TRAIN", screen_ids[1:])["per_task"]
            screen = compare({task: baseline[task] for task in screen_ids}, candidate)
            disposition = {"status": "screen_rejected", "candidate": version, "screen": screen}
            if screen["passed"]:
                parent = batch("confirmation-parent", "v0", "TRAIN", confirm_ids, slot=1)["per_task"]
                candidate = batch("confirmation-candidate", version, "TRAIN", confirm_ids, slot=1)["per_task"]
                confirmation = compare(parent, candidate)
                disposition.update(status="retained" if confirmation["passed"] else "confirmation_rejected",
                                   confirmation=confirmation)
                if confirmation["passed"]:
                    selected = version
        history.append(disposition)

    dispositions_path = run_root / "dispositions.json"
    write_json(dispositions_path, disposition)
    publisher = MainAgentModule(repo_root=REPO, run_root=run_root, budget=budget, cell=str(DESCRIPTOR))
    publisher.publish_selected(selected_version=selected, iteration_history=history, dispositions_path=dispositions_path)
    print(f"Published {selected} before reading TEST outcomes", flush=True)
    baseline_test = batch("test-baseline", "v0", "TEST", split.test)
    final_test = baseline_test if selected == "v0" else batch("test-final", selected, "TEST", split.test)
    write_json(run_root / "report.json", {
        "execution": "real OpenCode; deterministic local model and proposal/review rules",
        "business_opencode_version": load_config()["agent"]["opencode_version"],
        "train_count": len(split.train), "test_count": len(split.test), "selected_version": selected,
        "candidate_disposition": disposition, "train_creation_budget": budget.status(),
        "test_baseline": baseline_test["metrics"], "test_final": final_test["metrics"], "test_reused": selected == "v0",
        "batches": summaries, "elapsed_s": round(time.monotonic() - started, 2)})


if __name__ == "__main__":
    arguments = argparse.ArgumentParser()
    arguments.add_argument("run_id", help="New local run identifier")
    args = arguments.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", args.run_id):
        arguments.error("Invalid run identifier")
    output = ROOT / "runs" / args.run_id
    output.mkdir(parents=True, exist_ok=True)
    with (output / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run(output)
