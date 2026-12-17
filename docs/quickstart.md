# 跑通第一轮实验

已完成配置时，在仓库根目录执行一条命令。

```sh
uv run --locked rsi run
```

首次接入按[内网服务器首跑](internal/server-first-run.md)准备环境。将[业务交付清单](external/README.md)发给对接方，用[平台模板](../configs/platform.example.toml)配置测试服务、Git、题包、模型和存储。选择 [GEPA](../configs/gepa.experiment.example.toml) 或 [RRSI](../configs/rrsi.experiment.example.toml) 模板填写实验配置。平台不默认选择算法。

| 需求 | 操作 |
| --- | --- |
| 平时开跑 | 默认读取 `configs/platform.toml` 和 `configs/experiment.toml`。执行上述命令即可。 |
| 只检查配置和依赖 | `uv run rsi preflight`，会准备缓存、检查业务能力，不派发任务。 |
| 换一份实验配置 | `uv run rsi run experiments/other.toml`。平台配置在其他位置时设置 `RSI_CONFIG`。 |
| 查看结果 | 打开终端打印的 `directory`。看 `validation-report.json` 和 `experiment.lock.json`。 |

日常运行自动选择兼容组件、生成 ID 并保存版本锁。指定目标、审批锁、发布与回滚见[进阶操作](internal/runbook.md)。

## 本机联调案例

准备受支持的 OpenCode 可执行文件和可用的 Docker 环境。下例使用本地业务服务、测试模型和临时 Git 仓库，验证独立验收、发布、回放及回滚。把 `--runtime` 换为实际路径。

```sh
uv run rsi fetch-optimizer gepa@v1 .rsi/demo/gepa-v1.tar.gz
uv run python tests/e2e/author_invoice.py \
  --family opencode --algorithm gepa --target rules --holdout --verify-rollback \
  --runtime /path/to/opencode --source .rsi/demo/gepa-v1.tar.gz \
  --output "runs/quickstart-$(date +%Y%m%d-%H%M%S)"
```

检查输出目录里的 `demo-report.json`。该示例验证执行流程，业务效果需要用真实任务评估。
