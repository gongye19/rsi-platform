# 跑通第一轮实验

以下命令在仓库根目录执行。需要 Python 3.11+、uv、Git 和可用的 Docker。示例使用 GEPA 优化发票业务的 Harness。没有业务测试地址时，安装依赖后直接看[本机联调案例](#本机联调案例)。

## 1. 准备配置

```sh
uv sync --locked
docker info
mkdir -p experiments
cp -n configs/platform.example.toml configs/platform.toml
cp -n configs/gepa.experiment.example.toml experiments/invoice-gepa.toml
```

[平台配置](../configs/platform.example.toml)登记可复用的依赖。[实验配置](../configs/gepa.experiment.example.toml)选择本轮的 `business`、`benchmark`、`optimizer`、目标和预算。示例的登记名已经对应，先替换平台配置里的地址和凭据变量名。

| 登记项 | 开跑前确认 |
| --- | --- |
| `businesses` | [业务 API](external/business-agent-handoff.md) 可访问。`agent_id`、部署修订、槽位、运行时版本与能力响应一致。`timeout_seconds` 覆盖任务执行和附件下载。 |
| `harness_repositories` | [仓库](external/harness-repository-handoff.md)可读，命名空间允许 `<agent_id>/<harness_id>`。首次未激活基线时在实验的 `[baseline]` 填 `tag` 或完整 `commit`。 |
| `benchmarks` | 默认使用[发票题包](../examples/invoice_benchmark/)。更换时核对 ID、版本、公开输入及评分方式。 |
| `workers` | 填反思模型网关地址和模型名。`token_env` 只填环境变量名。示例需由运行环境注入 `RSI_INVOICE_TOKEN` 和 `RSI_REFLECTION_TOKEN`。 |
| `storage` | 路径相对平台配置文件解析。模板将数据保存在仓库根目录的 `.rsi/`。 |

配置放在其他位置时设置 `RSI_CONFIG`，或使用 `uv run rsi --config /path/to/platform.toml <子命令>`。

## 2. 导入题包并准备算法

```sh
uv run rsi benchmark import --ref invoice-payable@v2
uv run rsi benchmark show invoice-payable v2
GEPA_IMAGE=$(uv run rsi fetch-optimizer gepa@v1 | python3 -c 'import json, sys; print(json.load(sys.stdin)["image"])')
docker pull "$GEPA_IMAGE"
```

发票示例有 4 道训练题、2 道验证题，用 `text_exact` 比较金额。离线机器可以在 `optimizer_artifacts` 登记已校验的 `source_archive`，并预先导入[指定的镜像](../backend/rsi_platform/integrations/optimizers/plugins/gepa/releases/v1.toml)。使用其他组合请看 [RRSI](internal/runbook.md#rrsi-v1) 或 [FDA / NMC](internal/runbook.md#fda-与-nmc-固定题包)。

## 3. 发现目标、预检、运行

```sh
uv run rsi discover experiments/invoice-gepa.toml
```

从输出选择资源 ID，按模板填写 `[[targets]]`。省略时会选取兼容的资源。首次接入建议限制到一个目标，并确认业务试跑环境不会产生不可逆操作。

```sh
uv run rsi preflight experiments/invoice-gepa.toml --write-lock experiments/invoice-gepa.lock.json
uv run rsi run --lock experiments/invoice-gepa.lock.json --run-id invoice-gepa-01
```

预检后先核对 `selection`、`trial_budget` 和验收分集。条件变化时重新预检。每轮使用新 `--run-id`。终端实时显示进度，最终 JSON 写到标准输出。

## 4. 核对结果

打开终端打印的 `directory`。模板默认目录为 `.rsi/runs/invoice-gepa-01/`。

- `no_upgrade` 表示本轮没有可发布的改进，命令仍可正常退出。
- `accepted` 表示通过本轮评分规则。检查 `validation-report.json` 的退步题、验收集和基线，再按[发布与回滚步骤](internal/runbook.md#git-仓库与版本规则)操作。
- 失败或中断时先看 `run.log` 和 `state.json`，按[运行手册](internal/runbook.md#报错怎么读)排查。

## 本机联调案例

准备受支持的 OpenCode 可执行文件和上面的 GEPA 镜像。下例使用本地业务服务、测试模型和临时 Git 仓库，验证独立验收、发布、回放及回滚。把 `--runtime` 换为实际路径。

```sh
uv run rsi fetch-optimizer gepa@v1 .rsi/demo/gepa-v1.tar.gz
uv run python tests/e2e/author_invoice.py \
  --family opencode --algorithm gepa --target rules --holdout --verify-rollback \
  --runtime /path/to/opencode --source .rsi/demo/gepa-v1.tar.gz \
  --output "runs/quickstart-$(date +%Y%m%d-%H%M%S)"
```

检查输出目录里的 `demo-report.json`。该示例验证执行流程，业务效果需要用真实任务评估。
