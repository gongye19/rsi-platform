"""Exercise an author optimizer over HTTP and Git against a native invoice runtime."""

import argparse
import json
import os
import secrets
import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

from invoice.claude_code import PROMPT, RULES, SKILL, run_claude
from invoice.driver import cli, git, seed_git_demo
from invoice.receiver import NativeInvoiceService, QuietHandler
from invoice.scenario import (
    BASE,
    BASE_SKILL,
    BETTER,
    OPENCODE_AGENT_FILE,
    PERSONA_SELECTOR,
    SKILL_PATH,
)
from invoice.slots import artifact_digest
from rsi_platform.infrastructure.files import write_json
from rsi_platform.integrations.benchmarks.contracts import VALIDATION_BENCHMARK_FORMAT
from rsi_platform.integrations.harnesses.registry import ACTIVE_RELEASES
from rsi_platform.integrations.harnesses.inventory import resource_id
from rsi_platform.integrations.optimizers.registry import OPTIMIZERS
from rsi_platform.receiver import (
    BUNDLE_COMPONENT,
    BUNDLE_PROTOCOL,
    Binding,
    HarnessRepository,
    catalog_revision,
    runtime_identity,
)

HERE = Path(__file__).resolve().parent


def native_seed(family, target):
    if family == "claude-code":
        files = {RULES: BASE, PROMPT: "Return the invoice as USD n.nn.", SKILL: BASE_SKILL}
        locations = [("instructions_rules", RULES, []), ("system_prompt", PROMPT, []), ("skills", SKILL, [])]
    elif family == "dsh":
        files = {"cordis.patch.yml": json.dumps([{"id": "system-prompt", "config": {"personaPrefix": BASE}}])}
        locations = [("system-prompt.personaPrefix", "cordis.patch.yml", PERSONA_SELECTOR)]
    elif target == "system-prompt":
        files = {OPENCODE_AGENT_FILE: json.dumps({
            "$schema": "https://opencode.ai/config.json",
            "agent": {"invoice-auditor": {"mode": "primary", "prompt": BASE}},
        })}
        locations = [("system_prompt", OPENCODE_AGENT_FILE, ["agent", "invoice-auditor", "prompt"])]
    else:
        files = {"project/AGENTS.md": BASE}
        locations = [("instructions_rules", "project/AGENTS.md", [])]
    if target == "skill" and family != "claude-code":
        files[SKILL_PATH] = BASE_SKILL
        locations.append(("skills", SKILL_PATH, []))
    if target == "system-prompt" and family == "dsh":
        raise ValueError("Select rules to test the DSH Persona")
    position = -1 if target == "skill" else 1 if target == "system-prompt" and family == "claude-code" else 0
    return files, [{"component": component, "path": path, "selector": selector}
                   for component, path, selector in locations], resource_id(*locations[position])


def optimizer_fixture(root, algorithm):
    if algorithm == "gepa":
        (root / "reflection.md").write_text(f"```\n{BETTER}\n```\n", encoding="utf-8")
        return "fixture", "reflection.md"
    instruction = "Then subtract adjustment_cents from the gross."
    if algorithm == "skillopt":
        edits = [{"op": "append", "content": instruction}]
        replies = [
            {"contains": "merge", "message": {"content": json.dumps({"edits": edits, "patch": {"edits": edits}})}},
            {"contains": "skill", "message": {"content": json.dumps({"patch": {"edits": edits}, "edits": edits})}},
        ]
    elif algorithm == "skilladam":
        patch = f"--- a/SKILL.md\n+++ b/SKILL.md\n@@ -1 +1,2 @@\n {BASE}\n+{instruction}"
        momentum = {"id": "call_examples", "type": "function", "function": {
            "name": "set_examples_state", "arguments": json.dumps({"label": "absent", "examples_present": False})}}
        replies = [
            {"contains": "problem tracking list", "message": {"content": None, "tool_calls": [momentum]}},
            {"contains": "unified diff", "message": {"content": json.dumps({"reasoning": "Apply adjustments.", "patch": patch})}},
        ]
    else:
        operations = {"reasoning": "Keep the invoice adjustment rule.", "operations": [{"type": "ADD", "section": "FORMULAS & CALCULATIONS", "content": instruction}]}
        replies = [
            {"contains": "You are a master curator", "message": {"content": json.dumps(operations)}},
            {"contains": "You are an expert analyst and educator", "message": {"content": json.dumps({"analysis": instruction, "bullet_tags": []})}},
        ]
    filename = "optimizer-chat.json"
    write_json(root / filename, replies)
    return "chat-fixture", filename


def run(args):
    family, root = args.family, args.output.resolve()
    binary = args.runtime.resolve()
    node = args.node.resolve() if args.node else None
    command = [str(binary)] if not node else [str(node), str(binary)]
    artifact = artifact_digest(binary, node)
    reported = subprocess.check_output([*command, "--version"], text=True, timeout=15).split()
    supported = sorted(version for runtime, version in ACTIVE_RELEASES if runtime == family)
    matches = set(supported) & {token.removeprefix("v") for token in reported}
    if len(matches) != 1:
        raise ValueError(f"Expected {family} ({', '.join(supported)}), got {' '.join(reported)}")
    version, = matches
    files, resources, selected = native_seed(family, args.target)
    if args.algorithm == "ace":
        if args.target != "rules":
            raise ValueError("The ACE fixture uses project rules or DSH Persona")
        playbook = f"## FORMULAS & CALCULATIONS\n{BASE}\n\n## OTHERS"
        if family == "dsh":
            files["cordis.patch.yml"] = json.dumps([{"id": "system-prompt", "config": {"personaPrefix": playbook}}])
        else:
            files[resources[0]["path"]] = playbook
    if args.target == "multi":
        if family != "claude-code":
            raise ValueError("The two-component scenario uses the Claude Code invoice service")
        second = resource_id("system_prompt", PROMPT)
        targets = f"id = {json.dumps(selected)}\n[[optimization.targets]]\nid = {json.dumps(second)}"
    elif args.target == "create-rules":
        if family != "claude-code":
            raise ValueError("The create-rules scenario uses the Claude Code invoice service")
        rule_path = RULES
        files.pop(rule_path)
        resources = [entry for entry in resources if entry["path"] != rule_path]
        targets = f"component = \"instructions_rules\"\npath = {json.dumps(rule_path)}\ncreate = true"
    else:
        targets = f"id = {json.dumps(selected)}"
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
    baseline_ref, baseline_commit = seed_git_demo(root, editor, env, repository, runtime, files, resources)
    revision = catalog_revision(family, version)
    binding = Binding(business, "invoice.author.v1", "invoice.runtime", family, version, BUNDLE_PROTOCOL, revision, "invoice")
    for split in ("train", "val"):
        src = HERE / "invoice" / f"{split}.jsonl"
        rows = [json.loads(line) for line in src.read_text(encoding="utf-8").splitlines()]
        for idx, row in enumerate(rows):
            if args.target == "multi":
                stage = "system prompt" if idx % 2 else "project rules"
                row["public"].update(question=f"{row['public']['question']} [{stage}]", adjustment_cents=33 + idx)
                task = row["public"]
                amount = task["quantity"] * task["unit_price_cents"] - task["adjustment_cents"]
                row["expected"] = f"USD {amount // 100}.{amount % 100:02d}"
        (root / f"{split}.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    write_json(root / "benchmark.json", {
        "format": VALIDATION_BENCHMARK_FORMAT, "benchmark_id": "author-invoice", "version": "author-invoice.v2",
        "splits": {"train": "train.jsonl", "val": "val.jsonl"}, "grading": {"method": "text_exact"},
    })
    worker_mode, proposal_file = optimizer_fixture(root, args.algorithm)
    params = {"source_archive": str(args.source.resolve())}
    if args.algorithm == "gepa":
        params["reflection_minibatch_size"] = 2
    if args.image:
        params["sandbox_image"] = args.image
    author_parameters = ", ".join(f"{key} = {json.dumps(value)}" for key, value in params.items())
    max_proposals = 3 if args.algorithm == "gepa" else 12
    capture = '\n[capture]\noptimizer_debug = true\noptimizer_exports = ["best-skill"]\n' if args.capture_optimizer else ""
    config = root / "experiment.toml"
    namespace = {"business_id": business, "harness_id": "invoice"}
    with ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler) as server:
        server.business = NativeInvoiceService(root / "business", token, runtime_identity(binding, artifact),
                                               command, args.modules, namespace)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        worker.start()
        try:
            config.write_text(f"""[business]
agent_id = "{business}"
revision = "{binding.business_revision}"
url = "http://127.0.0.1:{server.server_port}"
token_env = "RSI_AUTHOR_DEMO_TOKEN"
poll_seconds = 0.03
[runtime]
id = "{binding.runtime_id}"
family = "{family}"
version = "{version}"
protocol = "{BUNDLE_PROTOCOL}"
catalog_revision = "{revision}"
slot = "invoice"
artifact_digest = "{artifact}"
allowed_operations = ["{BUNDLE_COMPONENT.operation}"]
[git]
repository = {json.dumps(str(origin))}
harness_id = "invoice"
baseline = "{baseline_ref}"
baseline_commit = "{baseline_commit}"
[algorithm]
name = "{args.algorithm}"
trace_events = ["runtime.activation", "model.requests", "business.output"]
parameters = {{ {author_parameters} }}
[budget]
max_trials = 18
max_proposals = {max_proposals}
[worker]
mode = "{worker_mode}"
proposal_file = "{proposal_file}"
[benchmark]
manifest = "benchmark.json"
[[optimization.targets]]
{targets}
{capture}""", encoding="utf-8")
            inventory = cli(env, "discover", config)
            cli(env, "preflight", config)
            search = cli(env, "run", config, "--output", root, "--run-id", "search")
            if search["state"] != "accepted":
                raise ValueError(f"Author optimizer did not pass independent evaluation: {search}")
            if args.capture_optimizer:
                index = json.loads((root / "search" / "artifact-index.json").read_bytes())
                indexed = {entry["path"] for entry in index["artifacts"]}
                expected = {"optimizer/native/best_skill.md", "optimizer/reflections.jsonl"}
                if not expected <= indexed:
                    raise ValueError(f"Optimizer capture is missing {expected - indexed}")
            bundle = root / "search" / "harness-bundle.json"
            changed = json.loads(bundle.read_text(encoding="utf-8"))["changed_slots"]
            if args.target == "multi" and set(changed) != {selected, second}:
                raise ValueError("The selected multi-component candidate must change both named text slots")
            release = cli(env, "publish", config, bundle, "--version", "v1")
            reloaded = cli(env, "replay", config, bundle, "--git-ref", repository.release_branch,
                           "--output", root, "--run-id", "release-reload")
            old = cli(env, "replay", config, bundle, "--git-commit", search["git_candidate"]["git_commit"],
                      "--output", root, "--run-id", "sha-reload")
            if (reloaded["score"], old["score"], reloaded["git_commit"]) != (1.0, 1.0, release["git_commit"]):
                raise ValueError("Git release or exact SHA did not reload the accepted candidate")
            rollback = verify_rollback(env, root, config, bundle, repository, release) if args.verify_rollback else None
            if rollback is not None and family == "claude-code":
                first_case = json.loads((root / "val.jsonl").read_text(encoding="utf-8").splitlines()[0])
                rollback["production_claude"] = [
                    verify_production_checkout(binary, root / "production-v2", repository, repository.release_branch,
                                               rollback["v2_release"]["git_commit"], first_case),
                    verify_production_checkout(binary, root / "production-v1", repository, release["git_ref"],
                                               release["git_commit"], first_case),
                ]
        finally:
            server.shutdown()
            worker.join()
    summary = {"runtime": runtime, "target": selected, "changed_slots": changed,
               "groups": inventory["capability_groups"], "search": search,
               "release": release, "release_reload": reloaded, "sha_reload": old, "rollback": rollback}
    write_json(root / "demo-report.json", summary)
    return summary


def verify_rollback(env, root, config, first_bundle, repository, first_release):
    second_config = root / "successor.toml"
    second_config.write_text(config.read_text(encoding="utf-8").replace("reflection.md", "reflection-v2.md"),
                             encoding="utf-8")
    (root / "reflection-v2.md").write_text(f"```\n{BETTER} Use the invoice payable field.\n```\n", encoding="utf-8")
    cli(env, "run", second_config, "--output", root, "--run-id", "search-v2")
    second_bundle = root / "search-v2" / "harness-bundle.json"
    second_release = cli(env, "publish", second_config, second_bundle, "--version", "v2")
    latest = cli(env, "replay", second_config, second_bundle, "--git-ref", repository.release_branch,
                 "--output", root, "--run-id", "v2-release-reload")
    rollback = cli(env, "replay", config, first_bundle, "--git-ref", first_release["git_ref"],
                   "--output", root, "--run-id", "v1-rollback")
    if (latest["score"] != 1.0 or rollback["score"] != 1.0 or rollback["git_commit"] != first_release["git_commit"]
            or latest["git_commit"] != second_release["git_commit"]
            or repository.load(repository.release_branch).commit != second_release["git_commit"]):
        raise ValueError("Rollback failed to reload v1 while the release branch remains on v2")
    return {"v2_release": second_release, "v2_reload": latest, "v1_rollback": rollback}


def verify_production_checkout(binary, workspace, repository, ref, commit, case):
    workspace.mkdir()
    checkout = workspace / "checkout"
    checkout.mkdir()
    git(checkout, "init")
    git(checkout, "fetch", "--no-tags", "--", repository.repository, ref)
    git(checkout, "checkout", "--detach", "FETCH_HEAD")
    if git(checkout, "rev-parse", "HEAD") != commit:
        raise ValueError("Production checkout resolved to a different commit")
    snapshot = repository.read(checkout, commit)
    session, result, _, visible, _ = run_claude(
        binary, workspace, checkout / repository.scope / "files", snapshot.files, case["public"])
    if result != case["expected"]:
        raise ValueError("Claude Code did not load the checked-out release")
    return {"ref": ref, "commit": commit, "session_id": session, "output": result, "visible_assets": visible}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--family", choices=sorted({family for family, _ in ACTIVE_RELEASES}), required=True)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--node", type=Path)
    parser.add_argument("--modules", type=Path)
    parser.add_argument("--target", choices=["rules", "skill", "system-prompt", "create-rules", "multi"], default="rules")
    parser.add_argument("--verify-rollback", action="store_true")
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--algorithm", choices=OPTIMIZERS, default="gepa")
    parser.add_argument("--image", help="Content-addressed runtime image for SkillOpt and ACE")
    parser.add_argument("--capture-optimizer", action="store_true", help="Verify SkillOpt debug and native export capture")
    parser.add_argument("--output", type=Path, required=True)
    print(json.dumps(run(parser.parse_args()), ensure_ascii=False))


if __name__ == "__main__":
    main()
