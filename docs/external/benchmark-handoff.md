# 业务 Benchmark 收集与交付规范

请提供一组能重复交给业务 Agent 执行的真实业务任务，以及每题的参考答案或评分标准。适用场景包括查表、查库、生成报告和绘图。业务或评测负责人负责题目、参考资料和判分口径，平台负责运行实验和组织评分。

**使用 Benchmark Workflow 时**，将同一服务器上的 Workflow SQLite 文件路径交给 RSI。RSI 只查询 `cases` 表中所选来源版本的题目修订，包含题面、评分规则、核验结论和时间，不读取个人评语。RSI 在本地选题、分组并冻结快照。业务 Agent 按题目的来源版本加载环境。[配置说明](../internal/experiment.md#从-workflow-选题)包含完整流程。下文适用于固定题包和外部评分服务。

## 1. 怎么收集和分组

- **收集业务真正要做的任务。** 每题写清输入、范围、期望输出和必须满足的要求。覆盖常见任务、当前容易答错的任务，以及业务重点关注的边界情况。
- **写清数据依赖。** Workflow 的 question 为纯文本，写明查询对象、时间范围、单位和上下文。业务 Agent 按来源 version_id 查询数据。基线和候选应使用同一份数据。
- **交付前至少划分两组。** `train` 给优化算法试跑和改进 Harness，`val` 用于候选比较，默认也用于最终验收。两组都要有题，题目 ID 全包唯一。重复题和同一任务的改写题放在同一组，验证集尽量覆盖主要业务场景。首批约 10 题时，可以从 6 条训练和 4 条验证起步。
- **参考信息单独交付。** `public` 放业务 Agent 执行任务时能看到的内容。参考答案、评分细则和判分证据放在 `expected`，由平台评分侧使用。已对接原评分服务时，私有参考由评分服务保管。

下方 v2 题包只含 `train` 和 `val`。如需用新题验收，可在 v3 快照中增加 `holdout`，在清单的 `splits.holdout` 中填写 `count` 和 `sha256`。保留题只用于最终验收和回放，题目 ID 和公开输入不得与其他组重复。

## 2. 交付文件和每题字段

请交付一个目录或压缩包。每份 JSONL 文件采用 UTF-8，每行一个完整 JSON 对象。

```text
<benchmark-id>-<version>/
├── benchmark.json    # 题包 ID、版本、分组文件和评分方式
├── train.jsonl       # 训练用例
└── val.jsonl         # 验证用例
```

| 用例字段 | 填写要求 |
| --- | --- |
| `id` | 必填。稳定、全包唯一的题目 ID，例如 `orders-001`。 |
| `split` | 必填。`train.jsonl` 中写 `train`，`val.jsonl` 中写 `val`。 |
| `public` | 必填。JSON 对象，至少包含非空的 `question`；其他字段按业务入口补充，例如 `dataset_ref`、`period` 和期望输出格式。 |
| `expected` | 必填。固定答案题填参考答案，开放题填评分标准和参考证据。已有评分服务且私有参考保留在评分端的题包，此字段填 `null`，交付时附上评分服务说明。 |
| `tags` | 可选。字符串数组，用于标记业务场景，例如 `["查表", "汇总"]`。 |

一个题包使用一种评分方式。可以按题型分别提交。题目内容、数据依赖、分组或评分规则发生变化时，保留 `benchmark_id` 并提交新的 `version`。

## 3. 固定答案或结构化结果

下面是一份可直接导入的示例。数值基于用于说明格式的测试数据。

`benchmark.json`

```json
{
  "format": "rsi.benchmark.v2",
  "benchmark_id": "order-summary",
  "version": "v1",
  "splits": {"train": "train.jsonl", "val": "val.jsonl"},
  "grading": {"method": "json_fields"}
}
```

`train.jsonl`

```jsonl
{"id":"orders-001","split":"train","public":{"question":"汇总 10 月的已完成订单量，返回包含 completed_orders 的 JSON。","dataset_ref":"orders-test-v1","period":"2025-10"},"expected":{"completed_orders":120},"tags":["查表"]}
```

`val.jsonl`

```jsonl
{"id":"orders-002","split":"val","public":{"question":"汇总 11 月的退款订单量，返回包含 refunded_orders 的 JSON。","dataset_ref":"orders-test-v1","period":"2025-11"},"expected":{"refunded_orders":18},"tags":["查表"]}
```

| `grading.method` | `expected` 形状 | 判分方式 |
| --- | --- | --- |
| `text_exact` | 字符串 | 去掉首尾空白后精确匹配，适合固定标签或短答案。 |
| `json_exact` | JSON 对象或数组 | 解析后整体匹配。 |
| `json_fields` | 非空 JSON 对象 | 按参考答案顶层字段逐项匹配，适合查表、数值和结构化输出。 |
| `artifact_checks` | 非空数组，每项填写 `artifact_id`、`media_type`，可选 `sha256` | 按附件 ID、类型和可选的文件摘要检查交付物。 |

请在题目中明确数值的单位、日期范围和必要的输出格式。使用附件评分时，请与业务接口约定一致的附件 ID。

## 4. 开放答案、报告和图表

开放题交付相同的三个文件，清单格式填 `rsi.benchmark-rubric-handoff.v1`，评分方式填 `rubric`。这是给平台团队的评分资料格式。平台收到后会按业务口径配置评审器，再登记为可运行的 Benchmark。已经有原评分器的题包，可以同时提供评分接口或运行说明，平台核对后按原评分口径接入。

`benchmark.json`

```json
{
  "format": "rsi.benchmark-rubric-handoff.v1",
  "benchmark_id": "order-analysis-report",
  "version": "v1",
  "splits": {"train": "train.jsonl", "val": "val.jsonl"},
  "grading": {"method": "rubric"}
}
```

每题的 `expected.criteria` 至少有一项。每项填写 `id`、`weight` 和三个判定说明 `full`、`partial`、`zero`。权重合计为 1。默认按满分 1、部分得分 0.5、零分 0 计算加权分。用 `expected.references` 数组列出核对事实的资料，每项用 `source` 标明资料位置或数据版本，可附参考事实 `facts`。如有整题判零的情形，用可选的 `expected.critical_failures` 字符串数组列出。评分要点可以是事实是否准确、证据是否支持结论、图表口径是否正确、指定文件是否交付。

下面是 `val.jsonl` 中的一条开放题，`train.jsonl` 沿用同样结构填写独立任务。

```jsonl
{"id":"report-004","split":"val","public":{"question":"基于测试订单数据，写一段简报分析 10 月至 11 月的已完成订单变化，并标明证据来源。","dataset_ref":"orders-test-v1"},"expected":{"references":[{"source":"orders-test-v1／monthly_orders","facts":{"2025-10":120,"2025-11":150,"change_pct":25}}],"criteria":[{"id":"facts","weight":0.6,"full":"两个月订单量和增长 25% 均正确","partial":"增长方向正确，部分数值缺失","zero":"增长方向错误或结论与数据不符"},{"id":"evidence","weight":0.4,"full":"给出表名和可复核的月份或查询口径","partial":"提及数据来源但缺少可复核的口径","zero":"结论无可验证来源"}],"critical_failures":["编造数据来源或查询结果"]}}
```

可提供一份参考报告供评审校对。开放题评分按上述要点评分，表达方式可以不同。

## 5. 两个实际题例

### 案例一：发票应付金额，固定答案

下面是发票核算验收实际使用的验证题。业务端接收单价、数量和调减额，计算后返回含币种的金额。数字单位为美分。

```jsonl
{"id":"test-01","split":"val","public":{"question":"What is the total amount payable for this invoice in USD?","quantity":11,"unit_price_cents":140,"adjustment_cents":75},"expected":"USD 14.65"}
```

评分方式是 `text_exact`。一次实际试跑返回 `USD 14.65`，得 1 分。平台只把 `public` 发送给业务，私有参考答案留在评分侧。

### 案例二：FDAbench-Lite 分析报告，开放答案

题包为 `fdabench-report`，含 40 道训练题和 20 道验证题。下面是实际验证题 `FDA0002` 的字段节选，`question` 为中文概述。任务要求结合数据库和公开研究，分析板球比赛中追分方获胜时剩余的出局名额（wickets），比较球队组合和场地条件，并提交分析报告。

```jsonl
{"id":"FDA0002","split":"val","public":{"task_id":"FDA0002","question":"分析 IPL 各赛季以剩余出局名额（wickets）衡量的胜差，并与 T20 世界杯及国际双边系列赛比较，结合文献解释球队和场地因素。","db":"soccer_2016","level":"hard","question_type":"report","tools_available":["schema","sql","document_search","document_read"]},"expected":null}
```

这套题包已接入原评分服务，参考报告和 Rubric 保存在评分端，所以 `expected` 为 `null`。平台提交最终回答及 `submitted-report` 文本附件评分。该题的一次实际评分为 **0.50**，四项分数分别为 SQL 准确性 **0**、外部资料整合 **0.5**、逻辑推理 **1**、完整性 **0.5**。

业务新做开放题时，可以把同类评分维度、参考数据和各档分数的判定标准写入 `expected`，由平台据此配置评分器。

## 6. 提交前检查

- 所有分集文件齐全，每行都是合法 JSON。同一个 ID、同一道题或同源改写题没有跨组重复。
- 给业务的 `public` 已包含实际运行所需输入。参考答案、判分细则和评分专用证据放在 `expected`，或交由已对接的原评分服务保管。
- 提供了可复现的数据版本和定位条件，平台和业务测试环境能拿到对应资料。
- 固定答案与选定评分方式的格式一致；开放题各评分项可独立判定，并有参考证据。

## 7. 通过 HTTP 交付（可选）

提供 HTTPS 测试地址、鉴权方式和脱敏响应样例。以下路径以 `/v1/benchmarks/{benchmark_id}/versions/{version}` 为前缀。

- **导出题包**。对前缀地址发送 `GET`，返回 `manifest` 和 `cases`。`cases.train`、`cases.val` 及可选的 `cases.holdout` 都是用例数组，每项与 JSONL 的一行结构一致。同一版本的题目及顺序必须固定。
- **远端评分**。另提供评分服务根地址、所需事件或附件及环境版本。在前缀后追加 `/grades`，用 POST 提交评分请求并携带 `Idempotency-Key`。异步任务在前缀后追加 `/grades/{grade_id}`，用 GET 查询结果。
