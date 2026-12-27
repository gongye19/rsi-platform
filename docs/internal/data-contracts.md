# 实验数据契约

供平台开发和联调使用。给接入方的独立说明见[业务 API](../external/business-agent-handoff.md)、[Benchmark 交付](../external/benchmark-handoff.md)和 [Harness 仓库](../external/harness-repository-handoff.md)。联调时对照[完整终态样例](../external/business-trace-v2.example.json)和[协议校验](../../backend/rsi_platform/protocols/trace.py)。

## 标准业务 HTTP

[字段、加载回执、Trace 和附件约束](../external/business-agent-handoff.md)与业务共用。[Workflow](experiment.md#从-workflow-选题) 按来源版本执行并核对 `receipt.version_id`。使用独立固定题包且业务从 Git 目录加载时，可调用 `rsi_platform.receiver.checkout_status(directory, loaded_commit)` 生成 `active_harness`，传入启动时实际加载的 SHA。接收器校验见 [receiver](../../backend/rsi_platform/receiver/)。

## RSI 的四张表

**从试跑查到题目**　`trials.candidate_id → candidates.id`，再沿 `candidates.experiment_id → experiments.id` 查到实验。用实验中的题集标识和版本取出快照，按 `trials.case_id` 查当时的题面、规则和分组。

| 表 | 主键 | 其他字段 |
| --- | --- | --- |
| `benchmark_snapshots` | `benchmark_id, version` | `package_digest` 校验题包，`manifest` 保存清单，`cases` 按分集保存题目 |
| `experiments` | `id` | `run_id` 是运行名称。`benchmark_id, benchmark_version` 引用快照。`baseline_commit` 固定基线，`optimizer` 记录优化器标识，执行参数见实验锁，`lock_digest` 对应完整实验锁。`state` 跟随执行阶段变化，终态写入 `result` 和 `archive_digest`，归档进度及失败原因分别在 `archive_state`、`archive_error` |
| `candidates` | `id` | `experiment_id` 关联实验，`native_digest` 校验原生内容。用主键 `id` 定位实验内的 `candidates/<id>/`，基线也占一行 |
| `trials` | `request_id` | `candidate_id, case_id, phase, ordinal, input_digest` 定位一次输入。`allocation, retry_of` 记录预算和重试来源。`state, trace_digest, score, feedback, error` 记录执行结果 |

[题集库](../../backend/rsi_platform/integrations/benchmarks/store.py) 在共享的 `benchmarks.sqlite3` 中。Workflow 模式下，RSI 在 Workflow 的 SQLite 库中按来源版本只读查询 `cases`，取指定或最新修订后筛选核验状态，再分组冻结。快照的 `version` 标识整套题和分组，每题的 `expected.version_id` 标识原始业务环境。每题都必须匹配实验锁中的 `benchmark.snapshot.source_version_id`。复用实验锁时按摘要取本地快照，后续改标不影响已锁定的题。仅使用证据的实验无需题集，两个引用字段均为空。

[实验账本](../../backend/rsi_platform/infrastructure/ledger.py) 位于每个运行目录的 `ledger.sqlite3`，保存后三张表。搜索和回放各自建账，同一份题集可以被多次引用。账本内的两个外键由 SQLite 约束，跨文件的快照引用由平台按标识和摘要校验。下例在运行目录中打开账本，替换首行的共享库路径后即可查询。

```sql
ATTACH DATABASE '/path/to/benchmarks.sqlite3' AS shared;
SELECT e.run_id, e.state, c.id AS candidate_id, c.native_digest, t.request_id, t.case_id,
       t.phase, t.score, s.benchmark_id, s.version, s.package_digest
FROM trials AS t
JOIN candidates AS c ON c.id = t.candidate_id
JOIN experiments AS e ON e.id = c.experiment_id
JOIN shared.benchmark_snapshots AS s
  ON s.benchmark_id = e.benchmark_id AND s.version = e.benchmark_version
ORDER BY t.ordinal;
```

**归档**　新实验的执行与归档状态统一从 `experiments` 读取。短反馈存入 `trials.feedback`，远程评分材料仍在 `grades/`。重建索引时同时校验关键账本字段和文件，重建失败不改变验收结论。完整配置见 `experiment.lock.json`。实验结束时对报告、配置、评分材料等文件的路径和哈希汇总计算 `archive_digest`。逐文件明细保存在 `artifact-index.json`。重建索引时核对汇总摘要，并按 `trials.trace_digest` 单独验证 Trace 和附件。独立的 `harness/` 目录自带内容校验，发布脚本无需读取归档。[归档实现](../../backend/rsi_platform/infrastructure/artifacts.py)

**题集备份**　Workflow 的 `question` 是独立题面。快照的 `public` 仅有 `question`，`expected` 存储每题的来源版本、修订、评分规则及核查信息。题集随共享 SQLite 库备份，实验配置、候选和运行证据随运行目录备份。回放依赖业务侧仍可加载指定版本。旧版含输入文件的快照保持原样，需要重新预检生成新版快照后再启动新实验。

**已有数据**　旧归档沿用原来的 `state.json` 和证据文件。　读取旧题集库不会修改文件。首次登记时 SQLite 在事务内将 `benchmark_versions` 改名为 `benchmark_snapshots`。历史实验账本保留原状，校验时兼容旧表。新实验不创建 `execution` 或 `records`。

## Benchmark 快照与评分

[交付格式和题例](../external/benchmark-handoff.md) · [HTTP 导出与评分 OpenAPI](../external/benchmark.openapi.yaml) · [快照实现](../../backend/rsi_platform/integrations/benchmarks/snapshot.py)

目录含 `benchmark.json` 和按分集划分的 UTF-8 JSONL。HTTP 导出一次返回 `manifest` 和 `cases`，最大 32,000,000 字节。远程使用 HTTPS。v2 需要 `train` 和 `val`，v3 可增加 `holdout`。各组非空，题目 ID 与公开输入跨组独立。

- 用例有 `id`、`split`、`public`、`expected`，可附 `tags` 和 `fixture_ids`。分集 `sha256` 按行序覆盖含私有参考的完整[规范 JSON](../../backend/rsi_platform/protocols/model.py)与换行。跨语言实现注意 `1.0` 的序列化。
- v3 清单包含身份、各分集题数和摘要、输入输出 Schema、`evaluator`、`fixtures`、`context` 和 `dataset_digest`。Schema 使用 Draft 2020-12。依赖按 ID、版本和摘要冻结。
- 评分器固定方法、版本、摘要、必要证据和失败策略。HTTP 评分端还需核对上游题包、评分器和分数类型，各分集公开输入必须一致。

| 方法 | 判分 |
| --- | --- |
| `text_exact`、`json_exact` | 对文本去除首尾空白后比较，或比较解析后的 JSON，JSON 对象键顺序无关。 |
| `json_fields` | 匹配的顶层字段占比。 |
| `artifact_checks` | 按附件 ID、媒体类型和可选 SHA-256 计算匹配占比。 |
| `http` | `expected=null`，评分端保留参考答案，按协议接收输出和证据并返回 0–1 分。 |

JSON 评分器版本 2 允许解释文字和代码块，要求只有一个完整的目标类型答案。多个同类型答案、截断、重复键或非有限数值均无效。已登记题包沿用锁定版本。

## 原版算法能读取什么

业务 Agent 生成答案，反思模型提出修改。候选冻结后平台独立验收。`holdout` 的题目与参考答案不会进入搜索。[验收规则](runbook.md#验收与归档检查)

### GEPA 0.1.4 的内部输入

启动时传入命名文本及 `train`、`val` ID。训练反馈按题目顺序给出公开输入、可共享输出、分数和评语，按需提供轨迹。验证只返回题号和分数，隐藏正文、结果、评语及 Trace。参考答案不进入投影。

[组件反馈](../../backend/rsi_platform/integrations/optimizers/plugins/gepa/trace.py)按资源 ID 优先选择使用事件、关联调用和关键步骤，超限标记截断。例如 OpenCode 1.18.31 的规则、命名提示和 Skill 正文分别使用 `model_system_text`、`named_agent_system_text` 和 `model_skill_body` 取证。

### RRSI v1

只读取训练题。反馈包含分数、目标 Agent 总 token、可共享输出和 Trace。缺少实际用量的测量不能用于有效比较。[配置与产物](runbook.md#rrsi-v1)

## 证据快照

`[[evidence]]` 登记 `ref = "guidance@v1"`、`kind` 和 `path`，可填 `business` 和 `expected_digest`。默认 `json@v1` 读取 `{"schema":"rsi.evidence.v1","kind":"expert_guidance","items":[...]}`，条目为对象。支持该输入的算法通过实验 `evidence` 数组选择，锁保存身份与摘要，回放从归档读取。

插件声明必需和可选类型，沙箱按 `ref` 和序号读取条目。仅依赖历史证据的 `EvidenceAnalysis` 需要显式 Git 基线和可核对的运行时身份，结果限于提案。[能力边界](architecture.md#后续维护边界)
