# 锂金属电池研究问答试点

这个场景示例用 OpenCode 和 GEPA 复现一条文献检索工作流。业务接收一个电化学问题，将它路由到文献库中的一个研究主题。OpenCode 实际调用 `battery_lookup` 对 SQLite 做参数化查询。业务核对生成的回答和 DOI，再交付最终 JSON 与含取证记录的附件。

数据来自一份固定的六条文献索引。里面保存了简短的中文归纳和原始 DOI，覆盖失活锂、库仑效率、无负极、容量配比、贫液和滴定气相色谱。数据库和工具归业务管理，GEPA 的目标组件是 Git 里的 `project/AGENTS.md`。 [文献索引](corpus.json) · [失活锂实验](https://doi.org/10.1038/s41586-019-1481-z) · [实用化参数研究](https://doi.org/10.1038/s41560-019-0338-x) · [容量比实验](https://doi.org/10.1038/s41560-021-00852-3)

## 跑一遍

按[安装指南](../../docs/internal/server-first-run.md)安装 `rsi`，准备 OpenCode 1.18.31 CLI、同版本的原生 npm 依赖目录以及 Docker。在仓库根目录运行以下命令。

```sh
rsi fetch-optimizer gepa /tmp/rsi-gepa.tar.gz
uv run python tests/e2e/battery_gepa.py \
  --runtime /path/to/opencode \
  --modules /path/to/node_modules \
  --source /tmp/rsi-gepa.tar.gz \
  --output /tmp/rsi-battery-research
```

脚本生成四道训练题、两道验证题，先从目录导入，再从有鉴权的本地 SQLite HTTP 导出接口导入同一版本。两次导入核对同一个快照摘要，修改训练题后重导入会被拒绝。GEPA 通过 `benchmark_id` 和 `version` 读取登记库，按回答和来源两个 JSON 字段评分。脚本同时启动独立业务服务与 SQLite 文献库，并创建临时 Git 仓库。OpenCode 和 GEPA 0.1.4 都实际运行，业务模型和 GEPA 反思模型使用可复现的 fixture。反思 fixture 只有收到 `harness.used` 组件证据才会返回改写建议。分数只验证这条工程链路和确定性条件下的引用改进。

结果在输出目录的 `demo-report.json`，其中包括 Benchmark 锁、两种导入结果、基线与候选成绩、Git 发布版本及精确 SHA 回放结果。脚本生成 `platform.toml` 及单独的实验 TOML。题包和 HTTP 来源下线后，实验从输出目录里的 `benchmarks.sqlite3` 加载冻结题目。四类记录在 `runs/search/traces/`，原生 OpenCode JSONL、模型交互和业务提交物在 `runs/search/artifacts/`。

## 从业务返回到算法输入

业务使用已有 HTTP 路由承载原始运行状态、最终回答和候选回执，附上 OpenCode 的 JSONL、网关交互和交付物。平台的接入适配器从这些证据生成统一的四类记录。原版 GEPA 通过平台回调获得训练分数、输出、与 `AGENTS.md` 相关的运行证据。验证阶段只获得逐题分数所需的数据。 [平台数据结构](../../docs/external/business-agent-handoff.md#终态与四类-trace-数据) · [接入适配](../../docs/internal/data-contracts.md#标准业务-http) · [GEPA 数据](../../docs/internal/data-contracts.md#gepa-014-的内部输入)

## 用公开 Benchmark 和真实模型跑实验

NMC 正极文献核验使用 GenData v3.0 发布的全部 50 道科学主张、参考判断和论文测量记录。脚本按原题组划分成 30 道训练题和 20 道验证题。`--validation-cases 15` 将整个 `v6-P5` 题组移到训练集，得到 35/15。OpenCode 在题目指定的文献集合内按测试条件排序，关键词相关性用于同分排序，每页返回 16 条测量记录。Agent 输出原始三分类标签和引用，评分按作者参考标签计算准确率。作者原实验提供论文全文。 [数据集及许可](https://huggingface.co/datasets/GenData-Research/scientific-verification) · [题包与数据源映射](nmc.py)

`--expanded-harness` 开放项目规则、命名 Agent Prompt 和三个 Skill 正文。基线启用 `nmc-evidence`，`nmc-search` 和 `nmc-verdict` 以有 frontmatter 的空正文作为预留位置。候选写入正文后，该次试跑会加载对应 Skill。用 `--preflight-only` 可以检查五个编辑目标和题包锁。 [NMC Harness 配置](nmc.py#L61)

从该数据集的固定提交 `339f1b02e2c518998d49b53c69c29337f4dffec5` 下载 `03_claim_verification/cases_dev.csv`、`04_reproducibility/piles.csv` 和 `records.csv`，使用原文件名放进同一目录。配置 `RSI_NMC_MODEL_URL`、`RSI_NMC_MODEL` 和 `RSI_NMC_MODEL_TOKEN`。模型接口使用 OpenAI 兼容的 Chat Completions。反思默认使用相同的端点、模型与凭据，可以分别设置 `RSI_NMC_REFLECTION_URL`、`RSI_NMC_REFLECTION_MODEL`、`RSI_NMC_REFLECTION_TOKEN`。

执行和分析请求都显式发送 `temperature=0`。执行侧发送 `thinking.type=disabled`，GEPA 分析侧发送 `thinking.type=enabled`，默认选择 `low`。可以通过 `--reflection-reasoning-effort` 选择 `low`、`high` 或 `max`。报告记录两侧请求配置，服务端实际推理用量以模型调用记录为准。

```sh
uv run python tests/e2e/nmc_gepa.py \
  --dataset /path/to/nmc-csv \
  --runtime /path/to/opencode \
  --modules /path/to/node_modules \
  --source /tmp/rsi-gepa.tar.gz \
  --business-workers 5 \
  --parallel-trials 5 \
  --max-proposals 6 \
  --reflection-batch-size 5 \
  --validation-repeats 3 \
  --output /tmp/rsi-nmc-live
```

`--business-workers` 控制业务执行槽位，默认 2。`--parallel-trials` 控制平台每批的并发，省略时采用业务槽位数。业务满载返回 503，模型接口另有自己的限流。脚本通过 Benchmark 登记库锁定题包，GEPA 最多提出 6 次改写，每批反思用 5 道训练题。验证默认每题独立跑 3 次。相比基线，至少多答对 2 次记提升，至少少答对 2 次记退步，其余记为无变化。选优使用这些逐题结果，提升题数大于退步题数时通过验收。显式设置其他重复次数时按逐题均分比较。

GEPA 根据 `val` 的逐题分数选出候选，平台用这组题完成验收。搜索成绩、验证逐题变化和实际并发峰值在 `nmc-report.json`，规则在 `proposals.json` 与 `selected-rule.json`。 [实验脚本](../../tests/e2e/nmc_gepa.py)

重复检索触发 OpenCode 工具拒绝时，有效的检索证据和原始事件会保留，未完成的回答记 0 分。其他运行故障仍按实验错误处理。
