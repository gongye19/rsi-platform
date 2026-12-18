# 实验数据契约

供平台开发和联调使用。给接入方的独立说明见[业务 API](../external/business-agent-handoff.md)、[Benchmark 交付](../external/benchmark-handoff.md)和 [Harness 仓库](../external/harness-repository-handoff.md)。联调时对照[完整终态样例](../external/business-trace-v2.example.json)和[协议校验](../../backend/rsi_platform/protocols/trace.py)。

## 标准业务 HTTP

[字段、加载回执、Trace 和附件约束](../external/business-agent-handoff.md)与业务共用。业务从 Git 目录加载时可调用 `rsi_platform.receiver.checkout_status(directory, loaded_commit)` 生成 `active_harness`，传入启动时实际加载的 SHA。接收器校验见 [receiver](../../backend/rsi_platform/receiver/)。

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
