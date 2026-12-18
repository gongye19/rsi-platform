"""Present interactive run summaries and machine-readable command results."""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path

from rsi_platform.application.commands.benchmark import import_benchmark, list_benchmarks, show_benchmark
from rsi_platform.application.commands.catalog import catalog, fetch_optimizer
from rsi_platform.application.commands.experiment import preflight, replay_bundle, run_experiment, validate_run_id
from rsi_platform.application.commands.publish import publish_run
from rsi_platform.application.releases.export import export_git
from rsi_platform.application.setup.baseline import discover
from rsi_platform.infrastructure.artifacts import rebuild_index
from rsi_platform.infrastructure.progress import progress, progress_log
from rsi_platform.integrations.harnesses.checkout import seed_harness
from rsi_platform.protocols.diagnostics import step
from rsi_platform.protocols.model import ExperimentError

DEFAULT_EXPERIMENT = Path("configs/experiment.toml")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="rsi", description="rsi run 自动预检并运行实验，结果保存在本地。发布需单独执行 rsi publish。",
        epilog=f"默认从当前目录的 configs/platform.toml 和 {DEFAULT_EXPERIMENT} 读取配置。")
    parser.add_argument("--config", dest="platform_config", type=Path,
                        help="平台配置，默认 RSI_CONFIG 或 configs/platform.toml")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)
    run = commands.add_parser("run", help="自动预检、试跑、验收并归档",
                              description="启动时自动检查配置和依赖。验收通过后将候选保存在本地，发布需单独执行 rsi publish。")
    run.add_argument("config", type=Path, nargs="?", help=f"实验配置，默认 {DEFAULT_EXPERIMENT}")
    run.add_argument("--lock", type=Path, help="使用已审批的预检锁")
    run.add_argument("--json", action="store_true", help="以 JSON 输出结果，重定向时自动启用")
    preflight_parser = commands.add_parser("preflight", help="可选，仅检查接入和准备依赖，不派发业务任务")
    preflight_parser.add_argument("config", type=Path, nargs="?", default=DEFAULT_EXPERIMENT,
                                  help=f"实验配置，默认 {DEFAULT_EXPERIMENT}")
    preflight_parser.add_argument("--write-lock", type=Path, help="另存预检锁，用于人工审批")
    commands.add_parser("catalog", help="查看运行时和组件支持范围")
    benchmark = commands.add_parser("benchmark", help="手动导入或查看题包")
    benchmark_commands = benchmark.add_subparsers(dest="benchmark_command", required=True)
    add_benchmark = benchmark_commands.add_parser("import", help="Validate and register one Benchmark version")
    source = add_benchmark.add_mutually_exclusive_group(required=True)
    source.add_argument("--directory", type=Path, help="Read benchmark.json and its split files from a directory")
    source.add_argument("--url", help="HTTP(S) base URL for the versioned Benchmark export")
    source.add_argument("--registration", type=Path, help="Read a versioned Benchmark registration TOML")
    source.add_argument("--ref", help="导入平台配置中登记的题包，可用短名或 id@version")
    add_benchmark.add_argument("--benchmark-id")
    add_benchmark.add_argument("--version")
    add_benchmark.add_argument("--token-env", help="Environment variable containing the optional HTTP Bearer token")
    benchmark_list = benchmark_commands.add_parser("list", help="List imported Benchmark versions")
    benchmark_list.add_argument("--benchmark-id")
    benchmark_show = benchmark_commands.add_parser("show", help="Verify and display a registered Benchmark manifest")
    benchmark_show.add_argument("benchmark_id")
    benchmark_show.add_argument("version")
    fetch = commands.add_parser("fetch-optimizer", help="提前下载并校验算法源码")
    fetch.add_argument("algorithm", help="Algorithm ID or id@platform-version")
    fetch.add_argument("destination", type=Path, nargs="?", help="Defaults to the shared configuration's archive path")
    fetch.add_argument("--commit", help="Select a registered optimizer source commit")
    discover_parser = commands.add_parser("discover", help="查看基线中的可选组件")
    discover_parser.add_argument("config", type=Path, nargs="?", default=DEFAULT_EXPERIMENT,
                                 help=f"实验配置，默认 {DEFAULT_EXPERIMENT}")
    replay_parser = commands.add_parser("replay", help="向业务重新提交已验收的候选")
    replay_parser.add_argument("config", type=Path)
    for command in (run, replay_parser):
        command.add_argument("--output", type=Path, help="输出根目录，默认使用存储目录下的 runs/")
        command.add_argument("--run-id", help="实验 ID，默认自动生成")
        command.add_argument("--quiet", action="store_true", help="隐藏实时进度，保留报错和运行日志")
    replay_parser.add_argument("bundle", type=Path)
    replay_parser.add_argument("--case-id", default=None)
    replay_ref = replay_parser.add_mutually_exclusive_group()
    replay_ref.add_argument("--git-commit", help="Replay this exact harness commit")
    replay_ref.add_argument("--git-ref", help="Load an experiment branch, release branch, or published tag")
    export = commands.add_parser("export-git", help="导出到指定的 Harness 工作区")
    export.add_argument("bundle", type=Path)
    export.add_argument("destination", type=Path)
    seed = commands.add_parser("git-seed", help="将原生基线和清单写入工作区")
    seed.add_argument("spec", type=Path)
    seed.add_argument("native", type=Path)
    seed.add_argument("checkout", type=Path)
    reindex = commands.add_parser("reindex", help="重建已结束实验的产物索引",
                                   description="Rebuild a finished run's index. Active or forcibly stopped "
                                               "runs without a final state cannot be indexed or resumed.")
    reindex.add_argument("run", type=Path)
    publish = commands.add_parser("publish", help="手动发布已验收的结果，推送远端 Harness 工作分支和新 Tag")
    publish.add_argument("run", type=Path, help="Run directory that holds harness-bundle.json and its experiment lock")
    publish.add_argument("--message", help="Short description of the accepted change")
    publish.add_argument("--version", required=True, help="Next repository-wide tag, e.g. v2")
    if argv is None:
        argv = sys.argv[1:]
    if not argv:
        parser.print_help()
        return 0
    args = parser.parse_args(argv)
    if args.command in {"run", "replay"}:
        args.run_id = args.run_id or uuid.uuid4().hex
        try:
            validate_run_id(args.run_id)
        except ValueError as exc:
            parser.error(str(exc))
    try:
        if args.command in {"run", "replay", "preflight"}:
            with progress_log(quiet=getattr(args, "quiet", False)):
                progress("rsi %s 读取配置", args.command)
                result = dispatch(args)
        else:
            result = dispatch(args)
    except KeyboardInterrupt as exc:
        _show_run_notes(exc)
        print("rsi: interrupted (Ctrl+C). Check any submitted remote jobs before restarting.", file=sys.stderr)
        return 130
    except (ExperimentError, OSError, ValueError) as exc:
        if os.environ.get("RSI_DEBUG"):
            raise
        _show_run_notes(exc)
        print(f"rsi: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # These come from a malformed document (a config, lock, manifest or service reply) or from a
        # platform defect. The traceback tells the two apart, so it is one environment variable away.
        if os.environ.get("RSI_DEBUG"):
            raise
        _show_run_notes(exc)
        detail = f"internal error ({type(exc).__name__})"
        if isinstance(exc, KeyError) and len(exc.args) == 1:
            # A dynamic lookup may contain an input value. Only show short field names.
            key = exc.args[0]
            if isinstance(key, str) and len(key) <= 64 and key.isascii() and key.isidentifier():
                detail = f"missing field {key!r} (KeyError)"
        print(f"rsi: {detail}. Set RSI_DEBUG=1 to see where it was raised", file=sys.stderr)
        return 1
    if args.command == "run" and not (args.json or args.quiet) and sys.stdout.isatty():
        print(_run_summary(result))
    else:
        print(json.dumps(result, indent=2 if args.command in {"catalog", "discover"} else None, ensure_ascii=False))
    return 0


def _run_summary(result: dict) -> str:
    state = result["state"]
    validated = "baseline_mean" in result
    outcome = {
        "accepted": "验收通过，候选已保存在本地，尚未发布",
        "no_upgrade": "验收未通过，保留基线" if validated else "算法选回基线，跳过独立验收",
        "proposed": "已生成提案，尚未验收",
        "no_change": "未产生改动",
    }
    lines = ["", f"实验结果  {result['run_id']}  ·  {result['optimizer']}",
             f"运行状态  {outcome.get(state, state)} ({state})"]
    if "trials" in result:
        lines.append(f"试跑次数  {result['trials']} / {result['max_trials']}（预算上限）")
    if validated:
        before, after = result["baseline_mean"], result["candidate_mean"]
        lines.extend([
            f"独立验收  {result['validation_split']}  ·  {result['validation_cases']} 题"
            f"  ·  得分下降 {result['regressed_cases']} 题",
            f"平均得分  基线 {before:.4f}  →  候选 {after:.4f}  （变化 {after - before:+.4f}）",
            "验收报告  validation-report.json",
        ])
    lines.extend([f"结果目录  {result['output']}", "运行日志  run.log"])
    if state == "accepted":
        lines.append("发布操作  审核 harness-bundle.json 后，按需手动执行 rsi publish")
    elif state == "proposed":
        lines.append("候选提案  harness-proposal.json")
    return "\n".join(lines)


def _show_run_notes(error: BaseException) -> None:
    for note in getattr(error, "__notes__", ()):
        if note.startswith(("步骤【", "Run details:", "Archive incomplete.", "Could not finalize failed run:")):
            print(f"rsi: {note}", file=sys.stderr)


def dispatch(args):
    with step(args.command, f"参数说明见 rsi {args.command} --help。"):
        return _dispatch(args)


def _dispatch(args):
    match args.command:
        case "catalog":
            return catalog()
        case "benchmark":
            if args.benchmark_command == "list":
                return list_benchmarks(args.benchmark_id, platform_config=args.platform_config)
            if args.benchmark_command == "show":
                return show_benchmark(args.benchmark_id, args.version, platform_config=args.platform_config)
            return import_benchmark(platform_config=args.platform_config, ref=args.ref, registration=args.registration,
                                    directory=args.directory, url=args.url, benchmark_id=args.benchmark_id,
                                    version=args.version, token_env=args.token_env)
        case "discover":
            return discover(args.config, platform_config=args.platform_config)
        case "preflight":
            return preflight(args.config, args.write_lock, platform_config=args.platform_config)
        case "fetch-optimizer":
            return fetch_optimizer(args.algorithm, args.destination, commit=args.commit, platform_config=args.platform_config)
        case "git-seed":
            return seed_harness(json.loads(args.spec.read_bytes()), args.native, args.checkout)
        case "reindex":
            return rebuild_index(args.run)
        case "publish":
            return publish_run(args.run, args.version, args.message)
        case "export-git":
            return export_git(json.loads(args.bundle.read_text(encoding="utf-8")), args.destination)
        case "run":
            if args.config is not None and args.lock is not None:
                raise ValueError("Select either an experiment TOML or --lock")
            if args.config is None and args.lock is None:
                args.config = DEFAULT_EXPERIMENT
            return run_experiment(args.config, args.output, args.run_id, lock_path=args.lock,
                                  platform_config=args.platform_config)
        case "replay":
            return replay_bundle(args.config, args.output, args.run_id, args.bundle, case_id=args.case_id,
                                 git_commit=args.git_commit, git_ref=args.git_ref, platform_config=args.platform_config)


if __name__ == "__main__":
    raise SystemExit(main())
