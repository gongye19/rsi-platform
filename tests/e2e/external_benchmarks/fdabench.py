"""Prepare, import, and exercise a registered FDABench report package."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import secrets
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path

from rsi_platform.infrastructure.files import write_json
from rsi_platform.infrastructure.ledger import Ledger
from rsi_platform.infrastructure.trace_archive import LocalTraceArchive
from rsi_platform.application.setup.config import load_settings
from rsi_platform.application.setup.registrations import read_experiment
from rsi_platform.integrations.benchmarks.snapshot import SNAPSHOT_FORMAT, http_evaluator
from rsi_platform.application.experiments.trials import independent_eval
from rsi_platform.integrations.harnesses.inventory import resource_id
from rsi_platform.protocols.model import canonical, digest
from rsi_platform.receiver import BUNDLE_PROTOCOL, HarnessRepository
from rsi_platform.receiver.model_gateway import serving

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[2]
BENCHMARK_ID = "fdabench-report"
SEED = 42
VALIDATION_REPEATS = 3
TRIAL_SCORE_DELTA = 0.125


def prepare_subset(checkout, path, train_count, val_count):
    original = json.loads((checkout / "configs/fdabench_split.json").read_bytes())
    prior = json.loads((checkout / "configs/datasets/fdabench-medium-20.json").read_bytes())
    subset = {"benchmark_id": BENCHMARK_ID, "version": f"lite-rs-train{train_count}-val{val_count}-s{SEED}"}
    for source, split, count in (("train", "train", train_count), ("test", "val", val_count)):
        original_ids = set(original[source])
        prior_ids = set(prior[source])
        if not prior_ids <= original_ids or not len(prior_ids) <= count <= len(original_ids):
            raise ValueError(f"Cannot extend the original {split} subset to {count} cases")
        rng = random.Random(f"{SEED}:{split}")
        added = rng.sample(sorted(original_ids - prior_ids), count - len(prior_ids))
        subset[split] = sorted(prior_ids.union(added))
    write_json(path, subset)


def export_package(dataset, manifest, directory):
    directory.mkdir()
    splits = {}
    for split, ids in dataset.splits.items():
        rows = [{"id": key, "split": split, "public": dataset.cases[key], "expected": None} for key in ids]
        payload = b"".join(canonical(row) + b"\n" for row in rows)
        (directory / f"{split}.jsonl").write_bytes(payload)
        splits[split] = {"count": len(rows), "sha256": hashlib.sha256(payload).hexdigest()}
    source = {"splits": splits, "input_schema": manifest["input_schema"], "output_schema": {"type": "string"},
              "fixtures": [{"id": "fdabench-runtime-data", "version": "1", "digest": dataset.environment[7:]}]}
    evaluator = http_evaluator({field: manifest[field] for field in ("benchmark_digest", "evaluator_digest", "score_kind")},
                               manifest["required_evidence"])
    write_json(directory / "benchmark.json",
               {"format": SNAPSHOT_FORMAT, "benchmark_id": dataset.id, "version": dataset.version,
                "dataset_digest": digest(source), **source, "evaluator": evaluator,
                "context": {"source": "FDAbench2026/Fdabench-Lite", "configuration": "report", "selection_seed": SEED}})


async def smoke(config, root):
    settings = load_settings(read_experiment(config))
    case = next(case for case in settings.benchmark.search_snapshot().cases if case.id == "FDA0023" and case.split == "train")
    baseline = settings.baseline_candidate()
    with Ledger(root, "smoke", 1, LocalTraceArchive(root)) as ledger:
        ledger.register(baseline)
        row, = await independent_eval(settings, ledger, baseline, (case,), "train")
        ledger.write_report("smoke-report.json", {"benchmark_lock": settings.benchmark.identity, **row})
        return row


def run(args):
    root = args.output.resolve()
    root.mkdir(parents=True)
    checkout = args.harnesslens.resolve()
    sys.path.extend((str(checkout), str(HERE.parent)))
    inherited_paths = [str(Path(path).resolve()) for path in os.environ.get("PYTHONPATH", "").split(os.pathsep) if path]
    os.environ["PYTHONPATH"] = os.pathsep.join([str(checkout), *inherited_paths])
    os.environ.update(HARNESSLENS_ROOT=str(checkout), HAI_FDABENCH_ARTIFACTS=str(root / "native-artifacts"))
    from harnesslens.core.config import load_repo_env
    from harnesslens.core.model_config import connection
    from business_service import BusinessService
    from harness_seed import RULE, SKILL, files_for
    from platform_driver import cli, git, seed_git_demo
    from providers import BenchmarkService, Dataset
    from service_http import Handler

    load_repo_env(checkout)
    select = root / "subset.json"
    prepare_subset(checkout, select, args.train_count, args.val_count)
    dataset = Dataset("fdabench", select)
    grade_token, business_token = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    grader = BenchmarkService(dataset, {"evaluation": grade_token}, root / "grader", args.parallel)
    export = root / "benchmark"
    export_package(dataset, grader.manifest, export)
    registered = cli(os.environ, "benchmark", "import", "--directory", export)
    write_json(root / "registration.json", registered)
    if args.mode == "import":
        return registered

    business = BusinessService(dataset, business_token, root / "business", args.parallel)
    binding = business.binding
    origin, editor = root / "origin.git", root / "editor"
    origin.mkdir()
    editor.mkdir()
    git(origin, "init", "--bare", "-b", "main")
    git(editor, "init", "-b", "main")
    repository = HarnessRepository(str(origin), business_id=binding.agent_id, harness_id=dataset.name)
    runtime = {"family": binding.family, "version": business.version, "artifact_digest": business.artifact}
    resources = [{"component": component, "path": path, "selector": []}
                 for component, path in (("instructions_rules", RULE), ("skills", SKILL))]
    baseline_ref, baseline = seed_git_demo(root, editor, os.environ, repository, runtime, files_for(dataset.name), resources)
    worker = connection("analysis")
    os.environ.update(RSI_FDA_GRADER_TOKEN=grade_token, RSI_FDA_BUSINESS_TOKEN=business_token,
                      RSI_FDA_REFLECTION_TOKEN=worker["api_key"])
    trial_budget = VALIDATION_REPEATS * (3 * args.val_count + (args.max_proposals + 2) * (10 + args.val_count))
    with (
        serving(ThreadingHTTPServer(("127.0.0.1", 0), Handler)) as business_http,
        serving(ThreadingHTTPServer(("127.0.0.1", 0), Handler)) as grade_http,
    ):
        business_http.app = business
        grade_http.app = grader
        config = root / "experiment.toml"
        config.write_text(f"""[business]
agent_id = "{binding.agent_id}"
revision = "{binding.business_revision}"
url = "http://127.0.0.1:{business_http.server_port}"
token_env = "RSI_FDA_BUSINESS_TOKEN"
timeout_seconds = {business.dataset.adapter.limits().timeout_s * 3 + 60}
poll_seconds = 1
[runtime]
id = "{binding.runtime_id}"
family = "{binding.family}"
version = "{binding.runtime_version}"
protocol = "{BUNDLE_PROTOCOL}"
catalog_revision = "{binding.catalog_revision}"
slot = "{binding.slot}"
artifact_digest = "{business.artifact}"
allowed_operations = ["edit_native_resources"]
[git]
repository = {json.dumps(str(origin))}
harness_id = "{dataset.name}"
baseline = "{baseline_ref}"
baseline_commit = "{baseline}"
[algorithm]
name = "gepa"
trace_events = ["model.summary", "business.output"]
parameters = {{source_archive = {json.dumps(str(args.source.resolve()))}, reflection_minibatch_size = 5, timeout_seconds = {args.search_timeout_seconds}}}
[worker]
mode = "chat-completions"
url = {json.dumps(worker['base_url'])}
model = {json.dumps(worker['model'].split('/', 1)[-1])}
token_env = "RSI_FDA_REFLECTION_TOKEN"
timeout_seconds = 240
model_options = {{temperature = 0, thinking = {{type = "enabled"}}, reasoning_effort = "low", max_tokens = 8192}}
[benchmark]
benchmark_id = "{dataset.id}"
version = "{dataset.version}"
package_digest = "{registered['package_digest']}"
[benchmark.grader]
url = "http://127.0.0.1:{grade_http.server_port}"
token_env = "RSI_FDA_GRADER_TOKEN"
timeout_seconds = 720
poll_seconds = 1
[budget]
max_trials = {trial_budget}
max_proposals = {args.max_proposals}
max_parallel_trials = {args.parallel}
validation_repeats = {VALIDATION_REPEATS}
validation_trial_score_delta = {TRIAL_SCORE_DELTA}
[[optimization.targets]]
id = {json.dumps(resource_id('instructions_rules', RULE))}
""", encoding="utf-8")
        preflight = cli(os.environ, "preflight", config)
        assert preflight["splits"] == {"train": args.train_count, "val": args.val_count}
        write_json(root / "preflight.json", preflight)
        if args.mode == "preflight":
            return preflight
        if args.mode == "smoke":
            return asyncio.run(smoke(config, root / "smoke"))
        return cli(os.environ, "run", config, "--output", root, "--run-id", "search",
                   timeout=args.search_timeout_seconds + 600)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--train-count", required=True, type=int)
    parser.add_argument("--val-count", required=True, type=int)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--harnesslens", type=Path, default=PROJECT.parent / "harnesslens")
    parser.add_argument("--parallel", default=2, type=int)
    parser.add_argument("--max-proposals", default=1, type=int)
    parser.add_argument("--search-timeout-seconds", default=21600, type=int)
    parser.add_argument("--mode", choices=("import", "preflight", "smoke", "run"), default="preflight")
    args = parser.parse_args()
    if args.mode != "import" and args.source is None:
        parser.error("--source is required outside import mode")
    if args.parallel < 1 or args.max_proposals < 1 or args.search_timeout_seconds < 1:
        parser.error("--parallel, --max-proposals and --search-timeout-seconds must be positive")
    print(json.dumps(run(args), ensure_ascii=False, indent=2))
