# RSI Platform

RSI Platform 在现有业务 Agent 上试跑不同的 Harness 配置，比较它们与基线的表现。平台用 Git 固定候选，在 Docker 里运行优化算法，调用业务 API 执行任务。验收通过后，由操作者审核并发布固定版本。

**日常运行**　配置完成后执行 `uv run rsi run`。只检查接入时执行 `uv run rsi preflight`。

**第一次使用**　按[快速上手](docs/quickstart.md)运行发票示例。还没有业务测试环境时，可以先做[本机联调](docs/quickstart.md#本机联调案例)。

| 我要做什么 | 入口 |
| --- | --- |
| 迁到内网实验机 | [内网服务器首跑指南](docs/internal/server-first-run.md) |
| 给接入方发要求 | [业务交付清单](docs/external/README.md) · [业务 API](docs/external/business-agent-handoff.md) · [Benchmark](docs/external/benchmark-handoff.md) · [Harness 仓库](docs/external/harness-repository-handoff.md) · [OpenCode 目录](docs/external/opencode-harness-template.md) |
| 配置实验 | [平台登记](configs/platform.example.toml) · [GEPA](configs/gepa.experiment.example.toml) · [RRSI](configs/rrsi.experiment.example.toml) · [FDA / NMC](configs/research.platform.example.toml) |
| 查看进度、验收或回滚 | [运行手册](docs/internal/runbook.md) · [异常排查](docs/internal/runbook.md#报错怎么读) |
| 联调接口、核对评分 | [数据契约](docs/internal/data-contracts.md) · [Benchmark OpenAPI](docs/external/benchmark.openapi.yaml) · [Trace 示例](docs/external/business-trace-v2.example.json) |
| 读代码或修改平台 | [按功能找代码](docs/internal/architecture.md#修改功能时从哪里入手) · [架构与测试](docs/internal/architecture.md) · [交互架构图](docs/internal/architecture.html) |

## 本地检查

需要 Python 3.11+、uv 和 Git。运行优化算法还需要 Docker。

```sh
uv sync --locked
uv run rsi catalog
uv run python -m unittest discover -s tests -q
```

维护文档时，每个主题保留一处完整说明，其他页面链接到对应章节。配置和协议示例以仓库中的模板为准。单篇指南尽量控制在 150 行内，新增内容时先合并重复段落。
