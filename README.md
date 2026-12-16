# RSI Platform

RSI Platform 为已有业务 Agent 运行 Harness 优化实验。平台管理 Runtime 版本、原生组件映射和原版优化算法。后端通过一份实验 TOML 冻结基线、执行候选、评分并验收。通过验收的候选经人工审核，由 CLI 发布到登记的 Git 仓库。

外部依赖统一登记在 `configs/platform.toml`。接入时填写业务 API、Benchmark、Harness 仓库和反思模型，运行时用一份实验 TOML 选择本轮组合。 [从配置到第一轮实验](docs/quickstart.md)

| 首次接入提供什么 | 内容 |
| --- | --- |
| 业务 API | 提供完整任务入口，支持按任务加载候选 Harness，返回最终结果、加载回执和可取得的 Trace。 |
| Benchmark | 提供 `train`、`val` 用例及参考答案或评分规则。可以交付文件，也可以使用版本化 HTTP 导出。 |
| Harness 仓库 | 每个业务提供一个 GitHub 或 GitLab 仓库及初始 Harness SHA 或 tag。原生文件平铺在分支根目录，需要并行维护的 Harness 使用独立的发布分支。 |

| 用途 | 文档 |
| --- | --- |
| 平台和实验模板 | [平台模板](configs/platform.example.toml) · [GEPA](configs/gepa.experiment.example.toml) · [RRSI](configs/rrsi.experiment.example.toml) · [FDA 与 NMC 平台模板](configs/research.platform.example.toml) · [发票示例题包](examples/invoice_benchmark/) |
| 转发给接入方 | [业务 Agent 接入](docs/external/business-agent-handoff.md) · [Benchmark 收集与交付](docs/external/benchmark-handoff.md) · [Harness 仓库接入](docs/external/harness-repository-handoff.md) |
| 理解架构、目录与扩展入口 | [架构与扩展](docs/internal/architecture.md) · [交互架构图](docs/internal/architecture.html) |
| 配置、运行、发布和回滚 | [运行手册](docs/internal/runbook.md) |
| 核对 HTTP、Trace、题包与评分 | [实验数据契约](docs/internal/data-contracts.md) |
| 查看前端原型 | [静态管理界面](console/README.md) |

开发使用 Python 3.11+、Git 和 Docker。依赖通过 `uv sync --locked` 安装。

```sh
uv run rsi catalog
uv run python -m unittest discover -s tests -q
```
