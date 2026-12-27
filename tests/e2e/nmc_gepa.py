"""Run original GEPA on published NMC claims with live task and reflection models."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from statistics import mean

from platform_driver import PROJECT, cli, git, seed_git_demo
from rsi_platform.infrastructure.files import write_json
from rsi_platform.application.releases.versions import read_candidate
from rsi_platform.integrations.harnesses.inventory import resource_id
from rsi_platform.receiver import BUNDLE_PROTOCOL, Binding, HarnessRepository, catalog_revision, runtime_identity
from rsi_platform.receiver.model_gateway import serving

sys.path.insert(0, str(PROJECT / "examples" / "battery_research"))
from nmc import BASE, BENCHMARK_ID, DATASET, GROUPS, REVISION, VERSION, NMCLiteratureBusiness, gepa_harness, write_packages
from service import RULE, ResearchHTTP

VALIDATION_REPEATS = 3
MINIMUM_CORRECT_DELTA = 2


class MatrixNMCBusiness(NMCLiteratureBusiness):
    gateway_timeout = 110
    agent_timeout = 240

    def execute(self, workspace, body):
        transient = re.compile(r"\b(?:429|502|503|504)\b|timeout|timed out|ECONNRESET|stream_partial", re.I)
        for attempt in range(2):
            stage = workspace / f"attempt-{attempt + 1}"
            stage.mkdir()
            super().execute(stage, body)
            terminal = stage / "result.json"
            result = json.loads(terminal.read_bytes())
            # The terminal result references the exported trace, not OpenCode's private workspace.
            for name in ("tmpdir", "xdg_cache_home", "xdg_data_home", "xdg_state_home"):
                directory = stage / name
                if directory.is_dir() and not directory.is_symlink():
                    shutil.rmtree(directory, ignore_errors=True)
            problem = (result.get("error") or {}).get("message", "")
            if attempt == 0 and result["state"] == "failed" and transient.search(problem):
                time.sleep(3)
                continue
            for item in stage.iterdir():
                if item != terminal:
                    item.rename(workspace / item.name)
            terminal.rename(workspace / terminal.name)
            stage.rmdir()
            return


def require_env(name):
    value = os.environ.get(name)
    if not value:
        raise ValueError(f"Set {name} to configure the live Benchmark model")
    return value


def search_candidates(root, baseline_id, val_count, validation_repeats):
    with closing(sqlite3.connect(root / "search" / "ledger.sqlite3")) as db:
        records = db.execute("SELECT id, native_digest FROM candidates ORDER BY rowid").fetchall()
        summary, variants = [], {}
        for identity, expected_digest in records:
            candidate = read_candidate(root / "search/candidates" / identity)
            if candidate.id != identity or candidate.native_digest != expected_digest:
                raise ValueError("Stored NMC candidate does not match its identity")
            variants[identity] = candidate
            rows = db.execute("""SELECT phase, case_id, score, trace_digest FROM trials
                                 WHERE candidate_id = ? AND state = 'graded' ORDER BY ordinal""", (identity,))
            splits = {"train": [], "val": []}
            for phase, case_id, score, trace_digest in rows:
                splits[phase].append({"case_id": case_id, "score": score, "trace_digest": trace_digest})
            val = defaultdict(list)
            for row in splits["val"]:
                val[row["case_id"]].append(row["score"])
            scores = [mean(values[:validation_repeats]) if validation_repeats > 1 else values[-1]
                      for values in val.values() if len(values) >= validation_repeats]
            summary.append({"candidate_id": identity, "is_baseline": identity == baseline_id, **splits,
                            "val_mean": mean(scores) if len(scores) == val_count else None})
    return summary, variants


def validation_changes(baseline, candidate):
    before = {row["case_id"]: row["score"] for row in baseline}
    after = {row["case_id"]: row["score"] for row in candidate}
    if before.keys() != after.keys() or len(before) != len(baseline) or len(after) != len(candidate):
        raise ValueError("Validation must compare the same distinct cases")
    return {"improved": [case_id for case_id in before if after[case_id] > before[case_id]],
            "regressed": [case_id for case_id in before if after[case_id] < before[case_id]]}


def peak_concurrency(run):
    events = []
    for path in (run / "traces").glob("*.json"):
        record = json.loads(path.read_bytes())
        span, = [span for span in record["trace"]["spans"] if span["parent_span_id"] is None]
        start = datetime.fromisoformat(span["started_at"])
        end = datetime.fromisoformat(span["ended_at"]) if span["ended_at"] else start
        if end > start:
            events.extend(((start, 1), (end, -1)))
    running = peak = 0
    for _, delta in sorted(events):
        running += delta
        peak = max(peak, running)
    return peak


def run(args):
    parallel = args.parallel_trials if args.parallel_trials is not None else args.business_workers
    if parallel > args.business_workers:
        raise ValueError("--parallel-trials must be within the configured business worker limit")
    root = args.output.resolve()
    root.mkdir(parents=True)
    model_url = require_env("RSI_NMC_MODEL_URL").rstrip("/").removesuffix("/chat/completions")
    reflection_url = os.environ.get("RSI_NMC_REFLECTION_URL", model_url).rstrip("/").removesuffix("/chat/completions")
    task_model = require_env("RSI_NMC_MODEL")
    reflection_model = os.environ.get("RSI_NMC_REFLECTION_MODEL", task_model)
    model_token = require_env("RSI_NMC_MODEL_TOKEN")
    task_options = {"temperature": 0, "thinking": {"type": "disabled"}}
    reflection_options = {"temperature": 0, "thinking": {"type": "enabled"},
                          "reasoning_effort": args.reflection_reasoning_effort, "max_tokens": 8192}
    if reflection_url == model_url:
        os.environ.setdefault("RSI_NMC_REFLECTION_TOKEN", model_token)
    else:
        require_env("RSI_NMC_REFLECTION_TOKEN")
    os.environ["RSI_NMC_BUSINESS_TOKEN"] = secrets.token_urlsafe(24)
    os.environ["RSI_BENCHMARK_REGISTRY"] = str(root / "benchmarks.sqlite3")
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    binary, modules = args.runtime.resolve(), args.modules.resolve()
    version = subprocess.check_output([str(binary), "--version"], text=True, timeout=15).strip()
    if version != "1.18.31" or json.loads((modules / "@opencode-ai/plugin/package.json").read_bytes())["version"] != version:
        raise ValueError("Use OpenCode CLI and Node modules version 1.18.31")
    with binary.open("rb") as stream:
        artifact = hashlib.file_digest(stream, "sha256").hexdigest()
    origin, editor = root / "origin.git", root / "editor"
    origin.mkdir()
    editor.mkdir()
    git(origin, "init", "--bare", "-b", "main")
    git(editor, "init", "-b", "main")
    namespace = {"business_id": "nmc-research", "harness_id": "verification"}
    repository = HarnessRepository(str(origin), **namespace)
    runtime = {"family": "opencode", "version": version, "artifact_digest": artifact}
    files, resources = (gepa_harness() if args.expanded_harness else
                        ({RULE: BASE}, [{"component": "instructions_rules", "path": RULE, "selector": []}]))
    target_ids = [resource_id(item["component"], item["path"], item["selector"]) for item in resources]
    targets = "".join(f"[[optimization.targets]]\nid = {json.dumps(identity)}\n" for identity in target_ids)
    _, baseline = seed_git_demo(root, editor, os.environ, repository, runtime, files, resources)
    revision = "nmc.v3" if args.expanded_harness else "nmc.v2"
    binding = Binding("nmc-research", revision, "nmc.opencode", "opencode", version, BUNDLE_PROTOCOL,
                      catalog_revision("opencode", version), "verification")
    groups, benchmark_version = GROUPS, VERSION
    if args.validation_cases == 15:
        moved = "v6-P5"
        groups = {"train": (*GROUPS["train"], moved), "val": tuple(group for group in GROUPS["val"] if group != moved)}
        benchmark_version = f"train35-val15-json2-{REVISION[:12]}"
    counts = write_packages(args.dataset.resolve(), root, groups=groups, version=benchmark_version)
    batch = min(counts["train"], args.reflection_batch_size)
    trial_budget = args.validation_repeats * (3 * counts["val"] + (args.max_proposals + 2) * (2 * batch + counts["val"]))
    comparison_setting = (f"validation_min_correct_delta = {MINIMUM_CORRECT_DELTA}\n"
                          if args.validation_repeats == VALIDATION_REPEATS else "")
    benchmark = cli(os.environ, "benchmark", "import", "--directory", root / "benchmark")
    config = root / "experiment.toml"
    with serving(ThreadingHTTPServer(("127.0.0.1", 0), ResearchHTTP)) as server:
        business_type = MatrixNMCBusiness if args.expanded_harness else NMCLiteratureBusiness
        server.business = business_type(
            root / "business", os.environ["RSI_NMC_BUSINESS_TOKEN"], runtime_identity(binding, artifact), namespace,
            baseline, binary, modules, model_url, task_model, model_token, source=args.dataset.resolve(),
            model_options=task_options, max_parallel_runs=args.business_workers, expanded_harness=args.expanded_harness,
        )
        config.write_text(f"""[business]
agent_id = "{binding.agent_id}"
revision = "{binding.business_revision}"
url = "http://127.0.0.1:{server.server_port}"
token_env = "RSI_NMC_BUSINESS_TOKEN"
poll_seconds = 0.4
timeout_seconds = {520 if args.expanded_harness else 175}
[runtime]
id = "{binding.runtime_id}"
family = "opencode"
version = "{version}"
protocol = "{BUNDLE_PROTOCOL}"
catalog_revision = "{binding.catalog_revision}"
slot = "{binding.slot}"
artifact_digest = "{artifact}"
allowed_operations = ["edit_native_resources"]
[git]
repository = {json.dumps(str(origin))}
harness_id = "{namespace['harness_id']}"
[algorithm]
name = "gepa"
parameters = {{ source_archive = {json.dumps(str(args.source.resolve()))}, reflection_minibatch_size = {batch} }}
[budget]
max_trials = {trial_budget}
max_proposals = {args.max_proposals}
max_parallel_trials = {parallel}
validation_repeats = {args.validation_repeats}
{comparison_setting}[worker]
mode = "chat-completions"
url = {json.dumps(reflection_url)}
model = {json.dumps(reflection_model)}
token_env = "RSI_NMC_REFLECTION_TOKEN"
timeout_seconds = 240
model_options = {{temperature = 0, thinking = {{type = "enabled"}}, reasoning_effort = "{reflection_options['reasoning_effort']}", max_tokens = {reflection_options['max_tokens']}}}
[benchmark]
benchmark_id = "{BENCHMARK_ID}"
version = "{benchmark_version}"
{targets}""", encoding="utf-8")
        preflight = cli(os.environ, "preflight", config)
        assert preflight["benchmark"]["lock"]["package_digest"] == benchmark["package_digest"]
        assert preflight["splits"] == counts
        assert preflight["worker"]["model_options"] == reflection_options
        assert {item["id"] for item in preflight["selection"]} == set(target_ids)
        preflight["database_revision"] = server.business.database_revision
        write_json(root / "preflight.json", preflight)
        if args.preflight_only:
            return preflight
        print(f"Locked {BENCHMARK_ID}@{benchmark_version}. Running {task_model} at {parallel}-way parallelism; "
              f"reflecting with {reflection_model}, up to {args.max_proposals} proposals and "
              f"{args.validation_repeats} runs per validation case.", file=sys.stderr, flush=True)
        search = cli(os.environ, "run", config, "--output", root, "--run-id", "search",
                     timeout=14400 if args.expanded_harness else 1900)
        validation = json.loads((root / "search" / "validation-report.json").read_bytes())
        if comparison := validation.get("validation_comparison"):
            changes = {key: comparison[key] for key in ("improved", "regressed")}
        else:
            changes = validation_changes(validation["baseline"], validation["candidate"])
        print(f"GEPA {search['state']}; validation {validation['baseline_mean']} → {validation['candidate_mean']}.",
              file=sys.stderr, flush=True)
        baseline_id = validation["baseline_id"]
        summary, variants = search_candidates(root, baseline_id, counts["val"], args.validation_repeats)
        write_json(root / "proposals.json", {"baseline": BASE, "rules": {identity: candidate.native["files"][RULE]
                   for identity, candidate in variants.items() if identity != baseline_id},
                   "candidate_files": {identity: candidate.native["files"] for identity, candidate in variants.items()}})
        write_json(root / "selected-rule.json", {"gepa_candidate_id": search["candidate_id"],
                   "rule": variants[search["candidate_id"]].native["files"][RULE], "state": search["state"]})
        report = {"source": DATASET, "revision": REVISION, "prompt_groups": groups, "counts": counts,
                  "database_revision": server.business.database_revision, "optimization_targets": target_ids,
                  "task_model": task_model, "reflection_model": reflection_model, "runtime": version,
                  "task_model_options": task_options, "reflection_model_options": reflection_options,
                  "business_workers": args.business_workers,
                  "max_parallel_trials": parallel, "max_proposals": args.max_proposals,
                  "validation_repeats": args.validation_repeats,
                  "peak_parallel_runs": peak_concurrency(root / "search"),
                  "training_cases_evaluated": len({row["case_id"] for candidate in summary for row in candidate["train"]}),
                  "search": search, "validation": validation, "search_comparison": summary,
                  "validation_changes": changes}
        write_json(root / "nmc-report.json", report)
    return report


if __name__ == "__main__":
    def positive_int(text):
        value = int(text)
        if value < 1:
            raise argparse.ArgumentTypeError("Expected a positive integer")
        return value

    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("dataset", "runtime", "modules", "source", "output"):
        parser.add_argument("--" + flag, required=True, type=Path)
    parser.add_argument("--business-workers", type=positive_int, default=2)
    parser.add_argument("--parallel-trials", type=positive_int)
    parser.add_argument("--max-proposals", type=positive_int, default=6)
    parser.add_argument("--reflection-batch-size", type=positive_int, default=5)
    parser.add_argument("--reflection-reasoning-effort", choices=("low", "high", "max"), default="low")
    parser.add_argument("--validation-repeats", type=positive_int, default=VALIDATION_REPEATS)
    parser.add_argument("--validation-cases", type=int, choices=(15, 20), default=20)
    parser.add_argument("--expanded-harness", action="store_true")
    parser.add_argument("--preflight-only", action="store_true")
    print(json.dumps(run(parser.parse_args()), ensure_ascii=False, indent=2))
