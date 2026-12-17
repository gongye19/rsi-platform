"""Run the invoice business from one platform config and one GEPA experiment TOML."""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import select
import subprocess
import sys
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue

from platform_driver import cli, git, push_business_revision, seed_git_demo
from rsi_platform.integrations.businesses.http_runner import submit_and_wait
from rsi_platform.infrastructure.http import JsonHttp
from rsi_platform.integrations.benchmarks.contracts import PACKAGE_FORMAT
from rsi_platform.receiver import (
    HarnessRepository,
    digest,
    validate_trace,
)
from rsi_platform.receiver.model_gateway import MODEL_PATH, serving

RULE = "project/AGENTS.md"
BASE = "# Invoice calculation\nCalculate gross as quantity times unit_price_cents. Report gross as net_cents."
FIX = "Calculate gross as quantity times unit_price_cents. Then subtract adjustment_cents from gross."
REFLECTION_MODEL = "invoice-gepa-reflection"


class ReflectionFixture(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        if self.path != MODEL_PATH:
            self.send_error(404)
            return
        if self.headers.get("Authorization") != f"Bearer {self.server.token}":
            self.send_error(401)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if request.get("model") != REFLECTION_MODEL or not request.get("messages"):
            self.send_error(400)
            return
        try:
            version = self.server.proposals.get_nowait()
        except Empty:
            self.send_error(409, "No reflection proposal scheduled")
            return
        response = json.dumps({"choices": [{"message": {"role": "assistant",
                               "content": f"```\n{FIX}\nRelease {version}.\n```"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)


@contextmanager
def serve(demo: Path, output: Path, env: dict, run_name: str):
    denv = {**env, "BUSINESS_PORT": "0", "BUSINESS_REQUESTS_DIR": str(output / run_name)}
    log = output / f"{run_name}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("w", encoding="utf-8") as stderr:
        process = subprocess.Popen([sys.executable, "-u", str(demo / "business/server.py")], cwd=demo,
                                   env=denv, stdout=subprocess.PIPE, stderr=stderr, text=True)
        try:
            if not select.select([process.stdout], [], [], 45)[0]:
                raise RuntimeError(f"Timed out starting business service, see {log}")
            line = process.stdout.readline()
            match = re.fullmatch(r"Business API listening on \('127\.0\.0\.1', (\d+)\)\n", line)
            if not match:
                raise RuntimeError(f"Business startup failed, see {log}")
            yield JsonHttp(f"http://127.0.0.1:{match[1]}", env["DEMO_BUSINESS_TOKEN"])
        finally:
            process.terminate()
            try:
                process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()


def make_benchmark(root: Path, demo: Path) -> dict:
    cases = [json.loads(line) for line in (demo / "platform/tasks.jsonl").read_text().splitlines()]
    validation = []
    for split, prefix in (("train", "train-"), ("val", "test-")):
        rows = [{"id": case["id"], "split": split,
                 "public": {key: case[key] for key in ("question", "quantity", "unit_price_cents", "adjustment_cents")},
                 "expected": case["answer"]} for case in cases if case["id"].startswith(prefix)]
        (root / f"{split}.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
        if split == "val":
            validation = rows
    (root / "benchmark.json").write_text(json.dumps({
        "format": PACKAGE_FORMAT, "benchmark_id": "harnesslens-invoice", "version": "startup-fixture.v1",
        "splits": {"train": "train.jsonl", "val": "val.jsonl"}, "grading": {"method": "text_exact"},
    }))
    return next(case for case in validation if case["public"]["adjustment_cents"])


def write_configuration(root, http, facts, repo, source, reflection_port):
    platform = root / "platform.toml"
    experiment = root / "experiment.toml"
    version = facts["runtime_version"]
    platform.write_text(f'''schema = "rsi.platform-config.v1"
[storage]
state_dir = "."
[defaults]
worker = "invoice-reflection@v1"
[defaults.budget]
max_trials = 30
max_proposals = 1
[defaults.capture]
optimizer_debug = true
[businesses."invoice-demo@v1"]
agent_id = "{repo.business_id}"
deployment_revision = "{facts['business_revision']}"
default_slot = "invoice"
[businesses."invoice-demo@v1".connection]
adapter = "http@v1"
base_url = "{http.base_url}"
token_env = "DEMO_BUSINESS_TOKEN"
poll_seconds = 0.05
[businesses."invoice-demo@v1".slots.invoice]
harness_repository = "invoice-harness@v1"
harness_id = "{repo.harness_id}"
expected_runtime = "opencode@{version}"
[harness_repositories."invoice-harness@v1"]
repository = {json.dumps(repo.repository)}
allowed_namespaces = ["{repo.business_id}/{repo.harness_id}"]
[benchmarks."harnesslens-invoice@startup-fixture.v1".source]
adapter = "directory@v1"
path = "."
[workers."invoice-reflection@v1"]
mode = "chat-completions"
url = "http://127.0.0.1:{reflection_port}/v1"
model = "{REFLECTION_MODEL}"
token_env = "RSI_INVOICE_REFLECTION_TOKEN"
[optimizer_artifacts."gepa@v1"]
source_archive = {json.dumps(str(source))}
''', encoding="utf-8")
    experiment.write_text('''schema = "rsi.experiment.v1"
business = "invoice-demo@v1"
benchmark = "harnesslens-invoice@startup-fixture.v1"
optimizer = "gepa@v1"
[baseline]
tag = "v0"
[parameters]
reflection_minibatch_size = 3
''', encoding="utf-8")
    return platform, experiment


def verify_production(http, name, case, release, tag):
    deadline = time.monotonic() + 60
    capabilities = http.request("/v1/capabilities", deadline=deadline)
    sha = release["git_commit"]
    assert capabilities["active_harness"]["git_commit"] == sha
    key = digest([name, sha])
    result = submit_and_wait(http, "/v1/production/runs", f"/v1/runs/{key}",
                             {"request_id": key, "task": case["public"]}, deadline, 0.05)
    assert result["output"] == case["expected"]
    assert result["receipt"]["git_commit"] == sha
    validate_trace(result["trace"], key, receipt=result["receipt"])
    evidence = result["trace"]["extensions"]
    assert evidence["harness_delivery"] == "production"
    assert f"Release {tag}." in evidence["runtime_report"]["candidate_files"][0]["content"]
    return {"git_commit": sha, "output": result["output"], "git_ref": result["receipt"]["git_ref"],
            "request_id": key, "session_id": result["receipt"]["session_id"],
            "tree_digest": result["receipt"]["activation_evidence"]["tree_digest"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", required=True, type=lambda value: Path(value).resolve())
    parser.add_argument("--opencode-config", required=True, type=lambda value: Path(value).resolve())
    parser.add_argument("--source", required=True, type=lambda value: Path(value).resolve())
    parser.add_argument("--output", required=True, type=lambda value: Path(value).resolve())
    args = parser.parse_args()
    root = args.output
    root.mkdir(parents=True)
    case = make_benchmark(root, args.demo)
    remote, editor = root / "origin.git", root / "editor"
    git(root, "init", "--bare", "-b", "main", str(remote))
    git(root, "init", "-b", "main", str(editor))
    repo = HarnessRepository(str(remote), "demo-invoice-service", "invoice")
    env = {"PATH": os.environ["PATH"], "DEMO_BUSINESS_TOKEN": secrets.token_hex(24), "PYTHONDONTWRITEBYTECODE": "1",
           "BUSINESS_RSI_HARNESS_ID": repo.harness_id, "BUSINESS_RSI_STATE_DIR": str(root / "deployed"),
           "BUSINESS_OPENCODE_CONFIG": str(args.opencode_config)}
    reflection_token = secrets.token_hex(24)
    cli_env = {**os.environ, "DEMO_BUSINESS_TOKEN": env["DEMO_BUSINESS_TOKEN"],
               "RSI_INVOICE_REFLECTION_TOKEN": reflection_token}
    results = {}
    releases = {}
    with serving(ThreadingHTTPServer(("127.0.0.1", 0), ReflectionFixture)) as model, \
            serve(args.demo, root, env, "business/experiments") as http:
        model.proposals = Queue()
        model.token = reflection_token
        facts = http.request("/v1/capabilities", deadline=time.monotonic() + 10)["runtime"]
        descriptor = {"family": facts["family"], "version": facts["runtime_version"], "artifact_digest": facts["artifact_digest"]}
        baseline_ref, baseline_commit = seed_git_demo(root, editor, cli_env, repo, descriptor, {RULE: BASE})
        platform, experiment = write_configuration(root, http, facts, repo, args.source, model.server_port)
        cli_env["RSI_CONFIG"] = str(platform)
        benchmark = cli(cli_env, "benchmark", "import", "--ref", "harnesslens-invoice@startup-fixture.v1")
        assert benchmark["splits"] == {"train": 6, "val": 3}, benchmark
        results.update(platform_config=platform.name, experiment_config=experiment.name, runtime=descriptor,
                       benchmark=benchmark, baseline={"git_ref": baseline_ref, "git_commit": baseline_commit})
        for tag in ("v1", "v2"):
            if tag == "v2":
                revision = push_business_revision(editor, repo)
                experiment.write_text(experiment.read_text().replace('tag = "v0"', f'commit = "{revision}"'))
            discovered = cli(cli_env, "discover", experiment)["git_harness"]
            refs_before = git(remote, "show-ref")
            preflight = cli(cli_env, "preflight", experiment)
            assert preflight["state"] == "compatible"
            assert preflight["git_harness"] == discovered
            assert set(preflight["target_compatibility"]) == {f"instructions_rules:{RULE}"}
            model.proposals.put(tag)
            run = cli(cli_env, "run", experiment, "--run-id", f"gepa-{tag}")
            assert run["state"] == "accepted", run
            assert run["baseline_mean"] == 1 / 3 and run["candidate_mean"] == 1, run
            assert model.proposals.empty() and git(remote, "show-ref") == refs_before
            run_dir = Path(run["output"])
            lock = json.loads((run_dir / "experiment.lock.json").read_bytes())
            assert lock["lock_digest"] == preflight["lock_digest"]
            assert lock["harness"]["repository_registration"]["ref"] == "invoice-harness@v1"
            assert lock["optimizer"]["worker"]["model"] == REFLECTION_MODEL
            assert (run_dir / "optimizer/reflections.jsonl").is_file()
            releases[tag] = cli(cli_env, "publish", run_dir, "--version", tag)
            results[tag] = {"baseline_mean": run["baseline_mean"], "candidate_mean": run["candidate_mean"],
                            "config_digest": lock["config_digest"], "lock_digest": lock["lock_digest"],
                            "evaluation_report": str((run_dir / "validation-report.json").relative_to(root)),
                            "release": releases[tag]}
        assert results["v1"]["config_digest"] != results["v2"]["config_digest"]
        assert git(remote, "for-each-ref", "refs/heads/experiments") == ""
        for name, tag in (("start-v1", "v1"), ("start-v2", "v2"), ("rollback-v1", "v1")):
            production_env = {**env, "BUSINESS_RSI_REPOSITORY": str(remote), "BUSINESS_RSI_HARNESS_VERSION": tag}
            with serve(args.demo, root, production_env, name) as production:
                results[name] = verify_production(production, name, case, releases[tag], tag)
        assert results["start-v1"]["tree_digest"] == results["rollback-v1"]["tree_digest"]
        assert results["start-v2"]["tree_digest"] != results["rollback-v1"]["tree_digest"]
        assert repo.load(repo.release_branch).commit == releases["v2"]["git_commit"]
        bundle = run_dir / "harness-bundle.json"
        replay = cli(cli_env, "replay", experiment, bundle, "--git-commit", releases["v2"]["git_commit"],
                     "--run-id", "historical-replay")
        assert replay["git_commit"] == releases["v2"]["git_commit"] and replay["score"] == 1
        results["replay-v2"] = {"git_commit": replay["git_commit"], "score": replay["score"]}
    (root / "result.json").write_text(json.dumps(results, indent=2) + "\n")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
