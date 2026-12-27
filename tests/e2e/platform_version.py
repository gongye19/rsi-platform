"""Local-only GEPA run against benchmark-workflow and a simulated business version service."""

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

from invoice.http_fixture import read_object, send
from platform_driver import publish, PROJECT, cli, commit, git, seed_git_demo
from rsi_platform.infrastructure.artifacts import read_state
from rsi_platform.receiver import (
    BUNDLE_PROTOCOL,
    CANONICAL_TRACE_FORMAT,
    Binding,
    HarnessRepository,
    catalog_revision,
    digest,
    restore_execution_upload,
    runtime_identity,
    validate_run_request,
)


class AgentData(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        version = int(self.path.removeprefix("/v1/platform-versions/"))
        self.server.lookups.append(version)
        if version not in self.server.versions:
            return send(self, 404, {"error": "unknown version_id"})
        send(self, 200, self.server.versions[version])


class BusinessAgent(BaseHTTPRequestHandler):
    """The agent queries the pinned business data using the public question."""

    def log_message(self, *_args):
        pass

    def do_GET(self):
        if not self.path.startswith("/v1/runs/"):
            self.server.live_queries += 1
            return send(self, 400, {"error": "live deployment is unrelated to the experiment"})
        key = self.path.removeprefix("/v1/runs/")
        send(self, 200, self.server.results[key])

    def do_POST(self):
        requested = self.headers.get("X-Platform-Version-Id", "")
        if self.path != "/v1/runs" or not requested.isdecimal():
            return send(self, 400, {"error": "missing version_id"})
        # Only the business owns this connection. Load the requested environment before the candidate.
        try:
            with urlopen(f"{self.server.data_url}/v1/platform-versions/{requested}", timeout=5) as response:
                facts = json.load(response)
        except HTTPError as exc:
            if exc.code == 404:
                return send(self, 409, {"error": "requested version_id unavailable"})
            raise
        body = read_object(self, 2_000_000)
        validate_run_request(body, experiment=True)
        key = body["request_id"]
        task = body["task"]
        assert set(task) == {"question"} and isinstance(task["question"], str)
        self.server.executions[key] = facts["version_id"]
        candidate, bundle = restore_execution_upload(
            body["harness_bundle"], facts["runtime"], "native", **facts["git_harness"]
        )
        native = self.server.directory / key
        if key not in self.server.results:
            bundle.materialize(candidate, native)
            rules = (native / "project/AGENTS.md").read_text()
            output = answer(task["question"], rules, facts)
            activation = dict(
                kind=bundle.component.evidence,
                request_id=key,
                session_id=key,
                stage="native",
                observations=bundle.observations(bundle.observe(native)),
                tree_digest=bundle.observe_tree(native, candidate),
            )
            receipt = dict(
                request_id=key,
                native_digest=candidate.native_digest,
                session_id=key,
                runtime_lock=bundle.runtime_lock,
                binding=asdict(candidate.binding),
                activation_evidence=activation,
                version_id=facts["version_id"],
                candidate_id=candidate.id,
            )
            at = datetime.now(timezone.utc).isoformat()
            root = dict(
                span_id="run",
                parent_span_id=None,
                kind="business",
                name="battery",
                status="completed",
                started_at=at,
                ended_at=at,
            )
            runtime = dict(
                root,
                span_id="runtime",
                parent_span_id="run",
                kind="runtime",
                name="mock",
                attributes=dict(
                    runtime_id=facts["runtime"]["runtime_id"], session_id=key, candidate_id=candidate.id,
                    kb_version=facts["kb_version"], db_version=facts["db_version"], code_version=facts["code_version"]
                ),
            )
            events = [
                dict(seq=i, at=at, span_id="runtime", type=t, data=d)
                for i, (t, d) in enumerate(
                    [
                        ("runtime.activation", activation),
                        ("model.summary", {"model": facts["models"][0]["model_id"]}),
                        ("step.output", {"content": {"kind": "inline", "value": output}}),
                    ],
                    1,
                )
            ]
            coverage = {
                k: dict(status="captured" if k in ("run", "execution") else "not_applicable")
                for k in ("run", "model", "execution", "artifacts")
            }
            trace = dict(
                format=CANONICAL_TRACE_FORMAT,
                request_id=key,
                trace_id=key,
                spans=[root, runtime],
                events=events,
                activation=activation,
                coverage=coverage,
                attachments=[],
            )
            self.server.results[key] = dict(
                request_id=key,
                state="completed",
                receipt=receipt,
                trace=trace,
                output=dict(media_type="text/plain", content=dict(kind="inline", value=output)),
            )
        send(self, 202, dict(request_id=key, state="queued"))


def answer(question, rules, facts):
    # Simulated read-only snapshots. An unavailable revision must never fall back to the latest data.
    # The data lives on the business side. The Workflow export contains no measurements.
    temperature = {"D7": 30, "D8": 25}[facts["db_version"]]
    capacity = {"A01": (2.0, 1.708), "A02": (2.0, 1.756), "A03": (2.0, 1.780)}
    threshold = {4: 85, 5: 85}[facts["kb_version"]]
    if "核对规程" not in rules:
        return "仅供参考，未复核。"
    if "缺测" in question:
        return "缺测不能直接填零，未测量与实测零容量含义不同。"
    if "JSON" in question or "最接近" in question:
        rates = {k: round(last / initial * 100, 1) for k, (initial, last) in capacity.items()}
        if "JSON" in question:
            return json.dumps(dict(rates, mean_pct=round(sum(rates.values()) / len(rates), 1),
                                   range_pp=round(max(rates.values()) - min(rates.values()), 1),
                                   reason="以初始容量为分母，三只电芯等权"), ensure_ascii=False)
        closest = min(rates, key=lambda k: abs(rates[k] - threshold))
        return f"{closest} 保持率为 {rates[closest]}%，高于阈值 {threshold}% 共 {rates[closest] - threshold:.1f} 个百分点。"
    if "温度" in question:
        return f"测量记录注明 {temperature} °C。"
    return f"规程只有严格低于 {threshold}% 才触发预警，等于阈值不预警。"


@contextmanager
def serving(server):
    with server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


def verify_sources(root, workflow_db):
    """Find the original revision via RSI even after Workflow has changed."""
    lock = json.loads((root / "search/experiment.lock.json").read_text())
    snapshot = lock["benchmark"]["snapshot"]
    with closing(sqlite3.connect(root / ".rsi/benchmarks.sqlite3")) as registry:
        assert registry.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [
            ("benchmark_snapshots",)
        ]
        payload = registry.execute(
            "SELECT cases FROM benchmark_snapshots WHERE benchmark_id=? AND version=? AND package_digest=?",
            (snapshot["benchmark_id"], snapshot["version"], snapshot["package_digest"]),
        ).fetchone()
    groups = json.loads(payload[0])
    assert {k: [r["id"] for r in v] for k, v in groups.items()} == {
        "train": ["B02", "B04"],
        "val": ["B01"],
    }
    assert all(set(r["public"]) == {"question"} for split in groups.values() for r in split)
    assert not list(root.rglob("*.files"))
    cases = {r["id"]: r["expected"] for split in groups.values() for r in split}
    assert {key: r["version_id"] for key, r in cases.items()} == {
        "B01": 105, "B02": 105, "B04": 105,
    }
    assert cases["B02"]["revision"] == 1 and cases["B02"]["decision"] is None
    assert "version_id" not in lock["business"]
    assert not {"version_id", "platform_version"} & lock["decision"].keys()
    assert snapshot["source_version_id"] == 105
    latest = workflow_db.execute("SELECT rubric FROM cases WHERE id='B02' AND revision=2").fetchone()
    assert json.loads(latest[0]) != cases["B02"]["rubric"]
    assert workflow_db.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0] == 4
    for name, verdict in (("search", "accepted"), ("replayed", "reloaded"),
                          ("baseline-replay", "reloaded"), ("unavailable", "failed")):
        assert not (root / name / "harness.git").exists()
        with closing(sqlite3.connect(root / name / "ledger.sqlite3")) as ledger:
            assert {x[0] for x in ledger.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {
                "experiments", "candidates", "trials"
            }
            assert not ledger.execute("PRAGMA foreign_key_check").fetchall()
            state = read_state(root / name)
            assert not (root / name / "state.json").exists()
            assert not list((root / name).glob("grades/*/feedback.json"))
            assert {"id", "experiment_id", "native_digest"} == {r[1] for r in ledger.execute("PRAGMA table_info(candidates)")}
            assert not ledger.execute("SELECT 1 FROM trials WHERE state='graded' AND feedback IS NULL").fetchone()
            experiment, = ledger.execute(
                """SELECT id, run_id, benchmark_id, benchmark_version, baseline_commit, lock_digest,
                          state, optimizer, result, archive_digest FROM experiments"""
            ).fetchall()
            assert experiment[:7] == (state["execution_id"], name, snapshot["benchmark_id"], snapshot["version"],
                                      lock["harness"]["git"]["baseline_commit"], lock["lock_digest"], verdict)
            assert experiment[7] == "gepa@v1"
            assert all(state[k] == v for k, v in json.loads(experiment[8]).items())
            assert len(experiment[9]) == 64 and state["archive_state"] == "complete"
            if verdict == "failed":
                continue
            trials = ledger.execute(
                """SELECT case_id, candidate_id, trace_digest, phase FROM trials
                   JOIN candidates ON candidates.id=trials.candidate_id
                   JOIN experiments ON experiments.id=candidates.experiment_id"""
            ).fetchall()
        assert trials and all(row[1] for row in trials)
        if name == "search":
            assert {row[0] for row in trials} == set(cases)
            assert {row[0] for row in trials if row[3] == "acceptance"} == {"B01"}
        for case_id, cid, trace_digest, _ in trials:
            assert (root / name / "candidates" / cid / "harness.json").is_file()
            ref = cases[case_id]
            source = workflow_db.execute(
                """SELECT c.version_id, t.runs FROM cases c JOIN tasks t ON t.id=c.task_id
                   WHERE c.id=? AND c.revision=? AND t.id=?""",
                (case_id, ref["revision"], ref["task_id"]),
            ).fetchone()
            raw = json.loads((root / name / "traces" / f"{trace_digest}.json").read_text())
            assert raw["receipt"]["candidate_id"] == cid and "git_commit" not in raw["receipt"]
            assert source["version_id"] == ref["version_id"] == raw["receipt"]["version_id"]
            attrs = raw["trace"]["spans"][1]["attributes"]
            assert (attrs["kb_version"], attrs["db_version"]) == {
                105: (4, "D7"), 106: (4, "D8"), 107: (5, "D8")
            }[ref["version_id"]]
            for run in json.loads(source["runs"]):
                if run["relation"] != "context":
                    assert workflow_db.execute(
                        "SELECT 1 FROM annotations WHERE task_id=? AND run_id=?",
                        (ref["task_id"], run["id"]),
                    ).fetchone()


def run(root, source, workflow):
    sys.path[:0] = [str(workflow / "backend"), str(workflow / "tests")]
    import storage
    from fixtures import llm
    from fixtures.langfuse import FixtureSource
    from workflow import Workflow

    database = root / "workflow.sqlite"
    feed = FixtureSource(mixed_versions=True)
    with closing(storage.connect(database)) as db:
        storage.initialize(db)
        with db:
            batch = Workflow(db, feed, llm)
            batch.daily()
            tasks = storage.workspace(db, "admin")[0]
            for task in tasks:
                if task["id"] not in ("T01", "T02", "T04", "T07", "T08"):
                    continue
                user = task["user_id"]
                for r in task["runs"]:
                    batch.annotate(user, dict(task_id=task["id"], run_id=r["id"], rating="有帮助"))
            assert not storage.benchmark_cases(db)
            assert batch.daily()["generated"] == 5
            for task in tasks:
                if task["id"] in ("T01", "T04", "T07", "T08"):
                    user = task["user_id"]
                    batch.review(user, dict(id="B" + task["id"][1:], revision=1, decision="没问题"))
            assert {r["version_id"] for r in storage.benchmark_cases(db)} == {105, 106, 107}
            assert len(storage.benchmark_cases(db)) == 5
            origin, editor = root / "origin.git", root / "editor"
            origin.mkdir()
            editor.mkdir()
            git(origin, "init", "--bare", "-b", "main")
            git(editor, "init", "-b", "main")
            repo = HarnessRepository(str(origin), "lithium", "opencode")
            runtime = dict(family="opencode", version="1.18.32", artifact_digest=digest("mock-engine"))
            _, original = seed_git_demo(
                root, editor, os.environ.copy(), repo, runtime, {
                    "project/AGENTS.md": "按经验简答。",
                    "project/opencode.json": '{"instructions":["AGENTS.md"]}\n',
                    "project/.opencode/skills/battery/SKILL.md":
                        "---\nname: battery\ndescription: 核查电池数据\n---\n同时列出倍率和循环条件。\n",
                }
            )
            (editor / "AGENTS.md").write_text("检查用户意图，按经验简答。")
            baseline = commit(editor, "Second compatible Harness baseline")
            git(editor, "push", "--", repo.repository, f"HEAD:{repo.release_branch}")
            binding = Binding(
                "lithium",
                "demo.v1",
                "battery.runtime",
                "opencode",
                "1.18.32",
                BUNDLE_PROTOCOL,
                catalog_revision("opencode", "1.18.32"),
                "opencode",
            )
            catalog = ThreadingHTTPServer(("127.0.0.1", 0), AgentData)
            agent = ThreadingHTTPServer(("127.0.0.1", 0), BusinessAgent)
            environment = dict(
                code_version="code-5",
                kb_version=4,
                db_version="D7",
                models=[dict(engine="opencode", model_id="business-model", model_version="2")],
                runtime=runtime_identity(binding, runtime["artifact_digest"]),
                git_harness=dict(business_id="lithium", harness_id="opencode"),
            )
            catalog.versions = {
                105: dict(environment, version_id=105),
                106: dict(environment, version_id=106, db_version="D8"),
                107: dict(environment, version_id=107, db_version="D8", kb_version=5, code_version="code-6",
                          models=[dict(engine="opencode", model_id="business-model-2", model_version="3")]),
            }
            catalog.lookups, agent.executions = [], {}
            agent.live_queries = 0
            agent.results = {}
            agent.directory = root / "business"
            agent.directory.mkdir()
            with serving(catalog) as data_url, serving(agent) as agent_url:
                agent.data_url = data_url
                platform = root / "platform.toml"
                archive = f"source_archive = {json.dumps(str(source.resolve()))}" if source else ""
                platform.write_text(f"""schema = "rsi.platform-config.v1"
[storage]
state_dir = ".rsi"
[workers."reflection@v1"]
mode = "fixture"
proposal_file = "proposal.md"
[optimizer_artifacts."gepa@v1"]
{archive}
[benchmarks."battery@workflow".source]
path = "workflow.sqlite"
[businesses."lithium@v1"]
agent_id = "lithium"
deployment_revision = "demo.v1"
benchmark = "battery@workflow"
[businesses."lithium@v1".connection]
base_url = "{agent_url}"
[businesses."lithium@v1".slots.opencode]
runtime_id = "battery.runtime"
artifact_digest = "{runtime['artifact_digest']}"
harness_repository = "lithium@v1"
[harness_repositories."lithium@v1"]
repository = {json.dumps(str(origin))}
allowed_namespaces = ["lithium/opencode"]
""")
                (root / "proposal.md").write_text("```\n核对规程，查询实验记录并说明计算口径。\n```\n")
                config = root / "experiment.toml"
                config.write_text(f"""schema = "rsi.experiment.v1"
business = "lithium@v1"
benchmark = "battery@workflow"
source_version_id = 105
review_status = "all"
validation_case_ids = ["B01"]
optimizer = "gepa@v1"
worker = "reflection@v1"
components = ["instructions_rules"]
[baseline]
commit = "{baseline}"
[parameters]
reflection_minibatch_size = 3
[budget]
max_parallel_trials = 2
max_trials = 24
max_proposals = 3
""")
                env = dict(os.environ, RSI_CONFIG=str(platform))
                lock = root / "preflight.json"
                invalid = root / "invalid.toml"
                for value in ("true", "0", "[105]", "[105, 106]", "999"):
                    invalid.write_text(config.read_text().replace("source_version_id = 105", f"source_version_id = {value}"))
                    rejected = cli(env, "preflight", invalid, expect=1)
                    assert "source_version_id" in rejected["error"] and not agent.results
                invalid.write_text(config.read_text().replace("source_version_id = 105", "source_version_ids = [105, 106]"))
                assert "source_version_ids" in cli(env, "preflight", invalid, expect=1)["error"]
                invalid.write_text(config.read_text().replace('review_status = "all"', 'review_status = "unreviewed"'))
                assert "at least two distinct inputs" in cli(env, "preflight", invalid, expect=1)["error"]
                invalid.write_text(config.read_text().replace(f'commit = "{baseline}"', ""))
                assert "[baseline]" in cli(env, "preflight", invalid, expect=1)["error"]
                invalid.unlink()
                reviewed = root / "reviewed.toml"
                reviewed.write_text(config.read_text().replace('review_status = "all"', 'review_status = "approved"'))
                check = cli(env, "preflight", reviewed)["benchmark_snapshot"]
                assert check["review_status"] == "approved"
                plan = cli(env, "preflight", config, "--write-lock", lock)
                assert not catalog.lookups and not agent.live_queries
                assert plan["git_harness"]["baseline_commit"] == baseline
                snapshot = plan["benchmark_snapshot"]
                assert "version_id" not in plan and "platform_version" not in plan
                assert snapshot["source_version_id"] == 105
                batch.annotate("lin", dict(
                    task_id="T02",
                    run_id="R03",
                    rating="部分帮助",
                    summary="补充计算要求",
                    required_observations="初始值与均值需注明精度",
                    prohibited_claims="无",
                ))
                # A pending draft does not hide the previous revision from preflight.
                pending = cli(env, "preflight", config)["benchmark_snapshot"]
                assert pending == snapshot
                assert batch.daily()["generated"] == 1
                batch.review("lin", dict(id="B02", revision=2, decision="有问题", feedback="补充均值精度"))
                exported = [r for r in storage.benchmark_cases(db) if r["id"] == "B02"]
                assert [(r["revision"], r["decision"]) for r in exported] == [(1, None), (2, "有问题")]
                assert cli(env, "preflight", config)["benchmark_snapshot"] != snapshot
                assert batch.daily()["generated"] == 1
                assert "四舍五入" in storage.latest(db, "B02")["question"]
                pinned = root / "pinned.toml"
                pinned.write_text(config.read_text().replace('review_status = "all"', 'case_revisions = { B02 = 2 }'))
                assert cli(env, "preflight", pinned)["benchmark_snapshot"]["case_revisions"] == {"B02": 2}
                batch.review("lin", dict(id="B02", revision=3, decision="没问题"))
                # A locked run and replay must work without Workflow access.
                offline_db = database.rename(root / "offline.sqlite")
                # The version-specific run must reject an unavailable environment, never fall back.
                versions = catalog.versions
                catalog.versions = {}
                unavailable = cli(
                    env, "run", "--lock", lock, "--output", root, "--run-id", "unavailable", expect=1
                )
                assert "409" in unavailable["error"] and not agent.results, unavailable
                catalog.versions = versions
                catalog.lookups.clear()
                result = cli(env, "run", "--lock", lock, "--output", root, "--run-id", "search")
                print(result, flush=True)
                assert result["state"] == "accepted"
                assert not (root / "search/harness-bundle.json").exists()
                with tempfile.TemporaryDirectory() as isolated:
                    folder = shutil.copytree(root / "search/harness", Path(isolated) / "harness")
                    rules = folder / "AGENTS.md"
                    content = rules.read_bytes()
                    rules.write_bytes(content + b"edited")
                    assert "candidate" in publish(env, folder, origin, expect=2).lower()
                    rules.write_bytes(content)
                    skill = ".opencode/skills/battery/SKILL.md"
                    for name in ("opencode.json", skill):
                        assert (folder / name).read_bytes() == (editor / name).read_bytes()
                    (folder / "extra.txt").write_text("unreviewed")
                    publish(env, folder, origin, expect=2)
                    (folder / "extra.txt").unlink()
                    release = publish(env, folder, origin)
                    assert git(origin, "show", f"v1:{skill}") == (folder / skill).read_text().strip()
                    assert release["version"] == "v1"
                    assert git(origin, "show", "v1:AGENTS.md") == content.decode().strip()
                header = json.loads(git(origin, "show", "v1:harness.json"))
                (root / "published-harness.json").write_text(json.dumps(header, indent=2) + "\n")
                summary = header["experiment"]
                assert (
                    len(summary) == 5
                    and "version_id" not in summary
                    and summary["benchmark"]["version"] == snapshot["version"]
                )
                replay = cli(
                    env,
                    "replay",
                    config,
                    root / "search/harness",
                    "--output",
                    root,
                    "--run-id",
                    "replayed",
                )
                assert replay["candidate_id"] == summary["candidate_id"] == release["candidate_id"]
                assert "candidate_commit" not in summary
                baseline_id = json.loads(lock.read_bytes())["decision"]["baseline_id"]
                # Replaying a baseline candidate must work without the source repo or the accepted folder.
                offline = root / "disabled.git"
                origin.rename(offline)
                try:
                    directory = root / "search/candidates" / baseline_id
                    rules = directory / "AGENTS.md"
                    original_rules = rules.read_bytes()
                    try:
                        rules.write_bytes(original_rules + b"edited")
                        rejected = cli(env, "replay", config, directory, "--case-id", "B01",
                                       "--output", root, "--run-id", "tampered", expect=1)
                        assert "candidate" in rejected["error"].lower(), rejected
                    finally:
                        rules.write_bytes(original_rules)
                    old = cli(env, "replay", config, directory,
                              "--case-id", "B01", "--output", root, "--run-id", "baseline-replay")
                    assert old["candidate_id"] == baseline_id and baseline_id != replay["candidate_id"]
                finally:
                    offline.rename(origin)
                assert replay["score"] > 0
                assert sorted(catalog.lookups) == sorted(agent.executions.values())
                assert set(agent.executions.values()) == {105}
                count = len(catalog.lookups)
                offline_db.rename(database)
                refreshed = cli(env, "preflight", config)
                assert refreshed["benchmark_snapshot"]["package_digest"] != snapshot["package_digest"]
                single = root / "auto-split.toml"
                single.write_text(config.read_text().replace('validation_case_ids = ["B01"]', ''))
                new = cli(env, "preflight", single)
                assert new["benchmark_snapshot"]["source_version_id"] == 105
                assert new["git_harness"]["baseline_commit"] == baseline != original
                single.write_text(single.read_text().replace(baseline, release["git_commit"]))
                continued = cli(env, "preflight", single)
                assert continued["git_harness"]["baseline_commit"] == release["git_commit"]
                assert len(catalog.lookups) == count and not agent.live_queries
                verify_sources(root, db)
                snapshots = {
                    "original": snapshot,
                    "after_edit": refreshed["benchmark_snapshot"],
                    "auto_split": new["benchmark_snapshot"],
                }
                (root / "snapshots.json").write_text(json.dumps(snapshots, indent=2) + "\n")
                print("PASS", snapshot["source_version_id"], "requests", len(agent.results), "replay", replay["score"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, help="预先下载的 GEPA 源码包，省略时使用 RSI 默认下载和缓存")
    parser.add_argument("--workflow", type=Path, default=PROJECT.parent / "benchmark-workflow")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.output:
        args.output.mkdir(parents=True)
        run(args.output.resolve(), args.source, args.workflow.resolve())
    else:
        with tempfile.TemporaryDirectory() as folder:
            run(Path(folder), args.source, args.workflow.resolve())
