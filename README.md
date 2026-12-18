# RSI Platform

RSI Platform 在现有业务 Agent 上试跑不同的 Harness 配置，比较它们与基线的表现。平台用 Git 固定候选，在 Docker 里运行优化算法，调用业务 API 执行任务。验收通过后，由操作者审核并发布固定版本。

**第一次使用**　在仓库根目录执行 `uv tool install .`，按[内网服务器 CLI 操作指南](docs/internal/server-first-run.md)配置平台，再从下表按算法和业务实际运行的 OpenCode 版本选一份实验模板。`rsi discover` 可查看当前算法能修改的组件。

**日常运行**　在配置所在项目的根目录执行 `rsi run`。平台自动预检并将实验结果归档到本机。发布需人工审核后单独执行 `rsi publish`。

| 我要做什么 | 入口 |
| --- | --- |
| 查看常用命令与操作演示 | [快速上手](docs/quickstart.md) · [RSI 操作演示（PDF）](docs/technical/RSI-操作演示.pdf) |
| 了解项目设计 | [RSI Platform 技术架构与设计原理](docs/technical/RSI-Platform-技术架构与设计原理.md) |
| 给接入方发要求 | [业务交付清单](docs/external/README.md) · [业务 API](docs/external/business-agent-handoff.md) · [Benchmark](docs/external/benchmark-handoff.md) · [Harness 仓库](docs/external/harness-repository-handoff.md) · [OpenCode 目录](docs/external/opencode-harness-template.md) |
| 配置平台 | [通用平台模板](configs/platform.example.toml) · [FDA / NMC 多业务示例](examples/research.platform.example.toml) |
| GEPA v1 × OpenCode | [1.18.31](configs/experiments/gepa/v1/opencode/1.18.31.example.toml) · [1.18.32](configs/experiments/gepa/v1/opencode/1.18.32.example.toml) · [2.5.1](configs/experiments/gepa/v1/opencode/2.5.1.example.toml) |
| RRSI v1 × OpenCode | [1.18.31](configs/experiments/rrsi/v1/opencode/1.18.31.example.toml) · [1.18.32](configs/experiments/rrsi/v1/opencode/1.18.32.example.toml) · [2.5.1](configs/experiments/rrsi/v1/opencode/2.5.1.example.toml) |
| 调整算法参数或授权范围 | [实验配置参考](docs/internal/experiment.md) |
| 查看进度、验收或回滚 | [运行手册](docs/internal/runbook.md) · [异常排查](docs/internal/runbook.md#报错怎么读) |
| 联调接口、核对评分 | [数据契约](docs/internal/data-contracts.md) · [Benchmark OpenAPI](docs/external/benchmark.openapi.yaml) · [Trace 示例](docs/external/business-trace-v2.example.json) |
| 读代码或修改平台 | [按功能找代码](docs/internal/architecture.md#修改功能时从哪里入手) · [架构与测试](docs/internal/architecture.md) · [交互架构图](docs/internal/architecture.html) |

## 开发检查（可选）

需要 Python 3.11+、uv 和 Git。运行优化算法还需要 Docker。

```sh
rsi catalog
uv run --locked python -m unittest discover -s tests -q
```

维护文档时，每个主题保留一处完整说明，其他页面链接到对应章节。配置和协议示例以仓库中的模板为准。单篇指南尽量控制在 150 行内，新增内容时先合并重复段落。
