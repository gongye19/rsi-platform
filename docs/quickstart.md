# 跑通第一轮实验

首次在仓库根目录执行 `uv tool install .`，按[内网服务器 CLI 操作指南](internal/server-first-run.md)填写 `configs/platform.toml` 和 `configs/experiment.toml`。以后在项目根目录启动实验只需一条命令。

```sh
rsi run
```

`run` 自动预检、选择兼容组件并保存实验锁。检查通过后即开始调用业务测试服务，结束后将结果归档到本机。**验收通过后检查结果目录里的配置、报告和 `harness/`。** 人工运行 [publish.py](../publish.py) 即可发布，具体命令见[发布手册](internal/runbook.md#git-仓库与版本规则)。

| 需求 | 操作 |
| --- | --- |
| 查看结果 | 打开终端打印的 `directory`。先看 `ledger.sqlite3` 的 `experiments` 表，进入独立验收后再看 `validation-report.json`。 |
| 查看帮助 | `rsi` 查看全部命令，`rsi run --help` 查看运行参数。 |
| 限定优化范围 | 在 `components` 数组中取消所需组件的注释。只用技能模式时，删除整个数组，选择一种模式。[三种模式](internal/server-first-run.md#实验配置-configsexperimenttoml) |
| 只检查接入 | `rsi preflight` 会准备缓存、检查业务能力，不派发任务。 |
| 换一份实验配置 | `rsi run experiments/other.toml`。平台配置在其他位置时设置 `RSI_CONFIG`。 |

指定目标、审批锁、手动发布与回滚见[进阶操作](internal/runbook.md)。

## 本机联调案例

准备受支持的 OpenCode 可执行文件和可用的 Docker 环境。下例使用本地业务服务、测试模型和临时 Git 仓库，验证独立验收、发布、回放及回滚。把 `--runtime` 换为实际路径。

```sh
rsi fetch-optimizer gepa@v1 .rsi/demo/gepa-v1.tar.gz
uv run python tests/e2e/author_invoice.py \
  --family opencode --algorithm gepa --target rules --holdout --verify-rollback \
  --runtime /path/to/opencode --source .rsi/demo/gepa-v1.tar.gz \
  --output "runs/quickstart-$(date +%Y%m%d-%H%M%S)"
```

检查输出目录里的 `demo-report.json`。该示例验证执行流程，业务效果需要用真实任务评估。
