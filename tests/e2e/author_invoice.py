"""Exercise an author optimizer over HTTP and Git against a native invoice runtime."""

import argparse
import hashlib
import json
import os
import secrets
import sqlite3
import subprocess
import threading
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from shutil import copyfile, copytree, ignore_patterns

from invoice.receiver import NativeInvoiceService, QuietHandler
from invoice.runtimes import OPENCODE_MODEL
from invoice.scenario import (
    BASE,
    BASE_SKILL,
    BETTER,
    OPENCODE_AGENT_FILE,
    SKILL_PATH,
    agent_prompt_selector,
)
from platform_driver import cli, commit, git, push_business_revision, seed_git_demo
from rsi_platform.infrastructure.files import write_json
from rsi_platform.integrations.benchmarks.contracts import PACKAGE_FORMAT
from rsi_platform.integrations.benchmarks.importing import directory_snapshot
from rsi_platform.integrations.benchmarks.snapshot import _split_metadata
from rsi_platform.integrations.harnesses.inventory import resource_id
from rsi_platform.integrations.harnesses.runtimes.releases import ACTIVE_RELEASES
from rsi_platform.receiver import (
    BUNDLE_PROTOCOL,
    Binding,
    HarnessRepository,
    catalog_revision,
    digest,
    runtime_identity,
)

HERE = Path(__file__).resolve().parent


def native_seed(target, version):
    if target == "system-prompt":
        group, agent_name, field = agent_prompt_selector(version)
        files = {OPENCODE_AGENT_FILE: json.dumps({
            "$schema": "https://opencode.ai/config.json",
            group: {agent_name: {"mode": "primary", field: BASE}},
        })}
        locations = [("system_prompt", OPENCODE_AGENT_FILE, [group, agent_name, field])]
    else:
        files = {"project/AGENTS.md": BASE}
        locations = [("instructions_rules", "project/AGENTS.md", [])]
    if target == "skill":
        files[SKILL_PATH] = BASE_SKILL
        locations.append(("skills", SKILL_PATH, []))
    return files, resource_id(*locations[-1])


def optimizer_fixture(root, algorithm):
    if algorithm == "rrsi":
        rule = "project/AGENTS.md"
        skill_edit = {"action": "edit_file", "path": SKILL_PATH, "old": BASE, "new": BETTER}
        rule_edit = {"action": "edit_file", "path": rule, "old": BASE, "new": "Load the invoice-check skill first."}
        done = {"action": "done", "summary": "Use invoice adjustment workflow",
                "edits": [{"id": "invoice-workflow", "component": "skill", "hypothesis": "Clarify adjustments",
                           "targets_mode": "workflow", "predicted_affected": ["task-0001"],
                           "retroactive_check": "Check payable amount"}]}
        replies = [("strict reviewer", {"verdict": "accept", "reasons": [], "risk_notes": []}),
                   ("You do NOT read traces yourself", {"action": "report"}),
                   (f"OK: edited {SKILL_PATH}", done), (f"OK: edited {rule}", skill_edit),
                   ("CONSTITUTION", rule_edit)]
        write_json(root / "reflection.json", [{"contains": pattern, "message": {"content": json.dumps(reply)}}
                                                for pattern, reply in replies])
        return "chat-fixture", "reflection.json"
    (root / "reflection.md").write_text(f"```\n{BETTER}\n```\n", encoding="utf-8")
    return "fixture", "reflection.md"


def write_configuration(root, args, binding, repository, port, selected):
    worker_mode, proposal_file = optimizer_fixture(root, args.algorithm)
    platform = root / "platform.toml"
    optimizer = f"{args.algorithm}@v1"
    image = f"sandbox_image = {json.dumps(args.image)}\n" if args.image and args.algorithm == "rrsi" else ""
    successor = """[workers."reflection-successor@v1"]
mode = "fixture"
proposal_file = "reflection-v2.md"
""" if args.verify_rollback else ""
    platform.write_text(f"""schema = "rsi.platform-config.v1"
[storage]
state_dir = ".rsi"
[defaults]
worker = "reflection@v1"
[workers."reflection@v1"]
mode = "{worker_mode}"
proposal_file = "{proposal_file}"
{successor}[optimizer_artifacts."{optimizer}"]
source_archive = {json.dumps(str(args.source.resolve()))}
{image}[benchmarks."author-invoice@author-invoice.v2".source]
adapter = "directory@v1"
path = "."
[businesses."invoice@v1"]
agent_id = "{binding.agent_id}"
deployment_revision = "{binding.business_revision}"
default_slot = "invoice"
[businesses."invoice@v1".connection]
base_url = "http://127.0.0.1:{port}"
token_env = "RSI_AUTHOR_DEMO_TOKEN"
poll_seconds = 0.03
[businesses."invoice@v1".slots.invoice]
harness_repository = "invoice@v1"
harness_id = "invoice"
expected_runtime = "opencode@{binding.runtime_version}"
[harness_repositories."invoice@v1"]
repository = {json.dumps(repository.repository)}
allowed_namespaces = ["{binding.agent_id}/invoice"]
""", encoding="utf-8")

    if args.algorithm == "rrsi":
        options = """[parameters]
T = 1
m = 1
k = 2
[budget]
max_trials = 40
max_proposals = 12
[validation]
repeats = 3
min_correct_delta = 2
"""
    else:
        operation = "replace_skill_body" if args.target == "skill" else "replace_text"
        options = f"""[parameters]
reflection_minibatch_size = 2
[budget]
max_trials = 18
max_proposals = 3
[[targets]]
id = {json.dumps(selected)}
operation = "{operation}"
"""
    config = root / "experiment.toml"
    config.write_text(f"""schema = "rsi.experiment.v1"
business = "invoice@v1"
benchmark = "author-invoice@author-invoice.v2"
optimizer = "{optimizer}"
{options}""", encoding="utf-8")
    return platform, config


def add_holdout(root: Path) -> None:
    snapshot = directory_snapshot(root)
    rows = [{"id": "final-01", "split": "holdout", "expected": "USD 9.50",
             "public": {"question": "What is the amount payable for this invoice in USD?",
                        "quantity": 5, "unit_price_cents": 200, "adjustment_cents": 50}}]
    manifest = snapshot.manifest
    manifest["splits"]["holdout"] = _split_metadata(rows)
    manifest["dataset_digest"] = digest({key: manifest[key] for key in ("splits", "input_schema", "output_schema", "fixtures")})
    (root / "holdout.jsonl").write_text(json.dumps(rows[0]) + "\n", encoding="utf-8")
    write_json(root / "benchmark.json", manifest)


def verify_holdout(run: Path) -> None:
    report = json.loads((run / "validation-report.json").read_bytes())
    if report["validation_split"] != "holdout" or report["validation_visible_to_search"]:
        raise ValueError("Holdout was visible during search")
    with closing(sqlite3.connect(run / "ledger.sqlite3")) as db:
        wrong = db.execute("SELECT count(*) FROM trials WHERE (phase='acceptance') != (case_id='final-01')").fetchone()
    if wrong != (0,) or [case["case_id"] for case in report["candidate"]] != ["final-01"]:
        raise ValueError("Holdout trials must be isolated from search")


def run(args):
    family, root = args.family, args.output.resolve()
    binary = args.runtime.resolve()
    command = [str(binary)]
    with binary.open("rb") as source:
        artifact = digest({"launcher": hashlib.file_digest(source, "sha256").hexdigest()})
    reported = subprocess.check_output([*command, "--version"], text=True, timeout=15).split()
    supported = sorted(version for runtime, version in ACTIVE_RELEASES if runtime == family)
    matches = set(supported) & {token.removeprefix("v") for token in reported}
    if len(matches) != 1:
        raise ValueError(f"Expected {family} ({', '.join(supported)}), got {' '.join(reported)}")
    version, = matches
    rrsi = args.algorithm == "rrsi"
    if rrsi and (not args.image or args.verify_rollback):
        raise ValueError("The RRSI fixture requires --image and uses its own release verification")
    files, selected = native_seed("skill" if rrsi else args.target, version)
    root.mkdir(parents=True)
    origin, editor = root / "origin.git", root / "editor"
    origin.mkdir()
    editor.mkdir()
    git(origin, "init", "--bare", "-b", "main")
    git(editor, "init", "-b", "main")
    token = secrets.token_hex(18)
    env = {**os.environ, "RSI_AUTHOR_DEMO_TOKEN": token, "GIT_TERMINAL_PROMPT": "0"}
    business = f"invoice-author-{family}"
    repository = HarnessRepository(str(origin), business, "invoice")
    runtime = {"family": family, "version": version, "artifact_digest": artifact}
    _, baseline_commit = seed_git_demo(root, editor, env, repository, runtime, files)
    revision = catalog_revision(family, version)
    binding = Binding(business, "invoice.author.v1", "invoice.runtime", family, version, BUNDLE_PROTOCOL, revision, "invoice")
    business_source = root / "business-source"
    copytree(HERE / "invoice", business_source, ignore=ignore_patterns("__pycache__", "*.jsonl"))
    git(business_source, "init", "-b", "main")
    code_commit = commit(business_source, "Snapshot the mock invoice business code", timestamp="2000-01-01T00:00:00Z")
    model_revision = digest({name: (business_source / name).read_text(encoding="utf-8")
                             for name in ("runtimes.py", "http_fixture.py")})
    business_versions = {"code_commit": code_commit, "data_version": None,
                         "model": {"id": OPENCODE_MODEL, "version": model_revision}}
    for split in ("train", "val"):
        source = HERE / "invoice" / f"{split}.jsonl"
        copyfile(source, root / source.name)
    write_json(root / "benchmark.json", {
        "format": PACKAGE_FORMAT, "benchmark_id": "author-invoice", "version": "author-invoice.v2",
        "splits": {"train": "train.jsonl", "val": "val.jsonl"}, "grading": {"method": "text_exact"},
    })
    if args.holdout:
        add_holdout(root)
    namespace = {"business_id": business, "harness_id": "invoice"}
    with ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler) as server:
        server.business = NativeInvoiceService(root / "business", token, runtime_identity(binding, artifact),
                                               command, args.modules, namespace, baseline_commit=baseline_commit,
                                               business_versions=business_versions)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        worker.start()
        try:
            platform, config = write_configuration(root, args, binding, repository, server.server_port, selected)
            env["RSI_CONFIG"] = str(platform)
            cli(env, "benchmark", "import", "--ref", "author-invoice@author-invoice.v2")
            inventory = cli(env, "discover", config)
            prepared = root / "preflight.lock.json"
            cli(env, "preflight", config, "--write-lock", prepared)
            server.business.business_versions = {**business_versions, "data_version": "changed-fixture-data"}
            try:
                drift = cli(env, "run", "--lock", prepared, "--output", root, "--run-id", "drift-check", expect=1)
                if "Experiment conditions changed since preflight" not in drift["error"]:
                    raise ValueError(f"The experiment did not reject preflight version drift: {drift}")
            finally:
                server.business.business_versions = business_versions
            search = cli(env, "run", "--lock", prepared, "--output", root, "--run-id", "search")
            if search["state"] != "accepted":
                raise ValueError(f"Author optimizer did not pass independent evaluation: {search}")
            bundle = root / "search" / "harness-bundle.json"
            lock = json.loads((bundle.parent / "experiment.lock.json").read_text())
            if (lock["business"].get("versions") != business_versions
                    or lock["business"]["active_harness_commit"] != baseline_commit
                    or lock["harness"]["git"]["baseline_commit"] != baseline_commit
                    or lock["harness"]["runtime_lock"]["version"] != version
                    or not lock["benchmark"]["snapshot"]["evaluator_digest"]):
                raise ValueError("The experiment lock did not capture the mock business and Benchmark versions")
            changed = json.loads(bundle.read_text(encoding="utf-8"))["changed_slots"]
            if rrsi and set(changed) != {selected, resource_id("instructions_rules", "project/AGENTS.md")}:
                raise ValueError("The selected multi-component candidate must change both slots")
            if rrsi:
                native = root / "search" / "optimizer" / "native"
                for name in ("frontier.json", "edit-history.jsonl"):
                    if not (native / name).is_file():
                        raise ValueError(f"RRSI experiment is missing {name}")
            if args.holdout:
                verify_holdout(bundle.parent)
                (bundle.parent / "artifact-index.json").rename(root / "initial-index.json")
                blocked = cli(env, "publish", bundle.parent, "--version", "v1", expect=1)
                if "rsi reindex" not in blocked["error"]:
                    raise ValueError("Missing archive did not block publication")
                cli(env, "reindex", bundle.parent)
            release = cli(env, "publish", Path(bundle).parent, "--version", "v1")
            reloaded = cli(env, "replay", config, bundle, "--git-ref", repository.release_branch,
                           "--output", root, "--run-id", "release-reload")
            old = cli(env, "replay", config, bundle, "--git-commit", search["git_candidate"]["git_commit"],
                      "--output", root, "--run-id", "sha-reload")
            if (reloaded["score"], old["score"], reloaded["git_commit"]) != (1.0, 1.0, release["git_commit"]):
                raise ValueError("Git release or exact SHA did not reload the accepted candidate")
            rollback = verify_rollback(env, root, config, bundle, repository, release) if args.verify_rollback else None
        finally:
            server.shutdown()
            worker.join()
    summary = {"runtime": runtime, "target": selected, "changed_slots": changed,
               "groups": inventory["capability_groups"], "search": search,
               "release": release, "release_reload": reloaded, "sha_reload": old, "rollback": rollback}
    write_json(root / "demo-report.json", summary)
    return summary


def verify_rollback(env, root, config, first_bundle, repository, first_release):
    revision = push_business_revision(root / "editor", repository)
    second_config = root / "successor.toml"
    original = config.read_text(encoding="utf-8")
    second_config.write_text(original.replace('optimizer = "gepa@v1"',
                                              'optimizer = "gepa@v1"\nworker = "reflection-successor@v1"') + f'\n[baseline]\ncommit = "{revision}"\n',
                             encoding="utf-8")
    (root / "reflection-v2.md").write_text(f"```\n{BETTER} Use the invoice payable field.\n```\n", encoding="utf-8")
    cli(env, "run", second_config, "--output", root, "--run-id", "search-v2")
    second_bundle = root / "search-v2" / "harness-bundle.json"
    second_release = cli(env, "publish", Path(second_bundle).parent, "--version", "v2")
    latest = cli(env, "replay", second_config, second_bundle, "--git-ref", repository.release_branch,
                 "--output", root, "--run-id", "v2-release-reload")
    rollback = cli(env, "replay", config, first_bundle, "--git-ref", first_release["git_ref"],
                   "--output", root, "--run-id", "v1-rollback")
    if (latest["score"] != 1.0 or rollback["score"] != 1.0 or rollback["git_commit"] != first_release["git_commit"]
            or latest["git_commit"] != second_release["git_commit"]
            or repository.load(repository.release_branch).commit != second_release["git_commit"]):
        raise ValueError("Rollback failed to reload v1 while the release branch remains on v2")
    return {"v2_release": second_release, "v2_reload": latest, "v1_rollback": rollback}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--family", choices=("opencode",), required=True)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--modules", type=Path)
    parser.add_argument("--target", choices=("rules", "skill", "system-prompt"), default="rules")
    parser.add_argument("--holdout", action="store_true", help="Exercise a third, acceptance-only split and offline reindexing")
    parser.add_argument("--verify-rollback", action="store_true")
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--algorithm", choices=("gepa", "rrsi"), default="gepa")
    parser.add_argument("--image", help="Content-addressed RRSI worker image")
    parser.add_argument("--output", type=Path, required=True)
    print(json.dumps(run(parser.parse_args()), ensure_ascii=False))


if __name__ == "__main__":
    main()
