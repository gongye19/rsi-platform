# RSI Platform

An experiment platform for agent harness evolution, built on [HarnessLens](https://github.com/jhxu5214/HarnessLens). Configure benchmarks, independent execution and analysis models, and permitted components; inspect component lineage and evaluation results in the experiment console.

[Public demo](https://rsi-platform-demo.vercel.app/experiments) · [中文文档](README_zh.md) · [Deployment guide](docs/INTRANET.zh-CN.md)

The public demo uses synthetic browser-local data and does not connect to a business agent or model API. Real experiments run through the local API and worker, with Python-function or HTTP business-agent connections.

Task startup requires independent execution/analysis model selections: [模型连接配置](docs/model-connections.zh-CN.md).

Internal Linux deployment without Docker: [Chinese deployment guide](docs/INTRANET.zh-CN.md).
Includes uv lockfile, local API/worker queue, experiment UI and offline dependency preparation.
Built-in benchmarks are **CRM Arena Pro** and **FDABench Lite · Reports**. CRM retains the configured 13-task integration (8 TRAIN / 5 TEST); see [CRM setup](docs/CRM.zh-CN.md) and [local run guide](docs/CRM-LOCAL-RUN.zh-CN.md). Tau², BIRD and Terminal-Bench are no longer built in. New benchmarks can use the [adapter protocol](docs/BENCHMARK-ADAPTERS.zh-CN.md).

The larger [FDABench-Lite report benchmark](docs/FDABENCH.zh-CN.md) is built in: 105 scored tasks (70 TRAIN / 35 TEST), 16 read-only databases, full-corpus PDF tools and continuous RS scoring. Download and prepare its data on the Linux server with `scripts/prepare_fdabench.py`.

Existing business agents can also be called through [Python functions or HTTP APIs](docs/BUSINESS-AGENTS.zh-CN.md).
Configuration-driven JSONL benchmarks reuse the same execution and optimization
flow; see the [benchmark adapter guide](docs/BENCHMARK-ADAPTERS.zh-CN.md).

## Upstream HarnessLens

**Verify Smarter, Evolve Further: Efficient Harness Evolution through
Behavior-Aware Verification**

This project extends the upstream paper implementation for OpenCode, Codex CLI, and
Pi Coding Agent, including the full TRAIN evolution loop and separate blind-TEST
evaluation entrypoints. The original MIT license and attribution are preserved.
The internal Python package keeps its `harnesslens` name.

[中文文档](README_zh.md)

Business Python/HTTP services that internally call OpenCode serve can use the
[prepared integration helpers and checklist](docs/BUSINESS-SERVE.zh-CN.md). Unknown
service details remain blank/draft; the native FDA runner is unchanged.

## Repository layout

```text
harnesslens/
  core/               configuration, budgets, persistence, and shared protocols
  evolution/          controller and the diagnosis/evolution stages
  harnesses/          editable surfaces, manifests, and agent-runtime adapters
  benchmarks/         benchmark task drivers, MCP servers, and grading logic
  evaluation/         rollout services and blind-TEST evaluation
  infrastructure/     process, proxy, provider, and container utilities
run_*.py              public full-loop and blind-TEST entrypoints
configs/              runtime benchmark configurations
assets/               vendored harness documentation
scripts/              setup, preflight, advanced stage tools, and maintenance
tests/                offline tests plus three live-runtime suites
runs/                 generated run artifacts (gitignored)
```

## Requirements

| | |
| --- | --- |
| Python | 3.11+ |
| Python packages | `pyyaml`, `httpx`, and `pytest`; CRM also needs the `crm` extra |
| Provider | An OpenAI-compatible chat-completions endpoint |
| Agent runtime | At least one of **opencode**, **codex**, or **pi** |
| Benchmarks | CRM data/PostgreSQL or FDABench data prepared locally (`scripts/prepare_fdabench.py`) or a custom JSONL benchmark |

The paper uses `deepseek-v4-flash-preview` for all target-agent and evolution
roles, OpenCode v1.17.13, Codex CLI v0.144.4, and Pi Coding Agent v0.80.10.
Benchmark data and agent runtimes are not vendored because they are large,
separately licensed dependencies; the reproducibility document pins their
versions and setup.

## Install

```bash
git clone https://github.com/gongye19/rsi-platform.git
cd rsi-platform

# Create .venv, install HarnessLens dependencies, and generate .env.
scripts/setup.sh

# Configure the provider.
$EDITOR .env  # DEEPSEEK_API_KEY; DEEPSEEK_BASE_URL is optional
```

## Environment setup

Agent runtimes are external dependencies; see
[docs/benchmarks.md](docs/benchmarks.md) for their resolution. FDABench data is
prepared locally with `scripts/prepare_fdabench.py`. Machine-specific
paths and provider settings are documented in
[docs/configuration.md](docs/configuration.md).

## Quickstart

```bash
.venv/bin/python scripts/check_env.py --cell fdabench --harness opencode
scripts/run_e2e.sh --run-id fdabench-001 --cell fdabench --harness opencode \
  --models-config configs/experiments/fdabench.toml
```

Choose another supported cell or harness with `--cell` and `--harness`. Reusing
the same `--run-id` resumes an interrupted run. Artifacts are written to
`runs/train/<run-id>/`; the selected harness is
`submission/final.json`, and `controller_state.json` records the checkpoint.

### Blind TEST evaluation

Blind TEST is intentionally separate from evolution. Run it only after the
TRAIN controller has produced `submission/final.json`:

```bash
.venv/bin/python run_test_candidate.py --benchmark fdabench --harness opencode \
  --run-id fdabench-001-test \
  --patch-json runs/train/fdabench-001/submission/final.json
```

`run_test_baseline.py` evaluates the corresponding unmodified harness with the
same blind protocol.

## Tests

```bash
scripts/run_tests.sh
```

Pass `--live` to include real runtime and provider checks.

## Documentation

| Document | Contents |
| --- | --- |
| [docs/architecture.md](docs/architecture.md) | modules, verification protocol, and artifacts |
| [docs/configuration.md](docs/configuration.md) | environment variables and runtime behavior |
| [docs/benchmarks.md](docs/benchmarks.md) | benchmark checkouts, pinned revisions, and environment setup |
| [docs/troubleshooting.md](docs/troubleshooting.md) | common failures and diagnostics |

## Scope and limitations

Historical paper results cover a broader benchmark matrix than this deployment.
The configured native benchmarks are CRM, FDABench, and DataClawBench.
Interaction units make the budget auditable, but they do not
normalize tokens, latency, or monetary cost across roles and environments.
Behavior-aware evolution is most effective when multiple tasks expose a shared,
controllable behavior; highly diverse task sets may correctly yield no edit
because isolated fixes lack transferable evidence.

## License

HarnessLens is released under the [MIT License](LICENSE). Vendored documentation
under `assets/` retains its upstream terms; benchmark data and agent runtimes are
not distributed here.

Benchmark definitions are discovered from [`benchmarks/<id>/benchmark.toml`](benchmarks/README.md).
Reusable initial and evolved Harnesses live in [`harnesses/`](harnesses/README.md).
Data counts/domains follow the selected benchmark; generated Harness versions stay local.
