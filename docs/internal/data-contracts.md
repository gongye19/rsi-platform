# 实验数据契约

供平台开发和联调使用。给接入方的独立说明见[业务 API](../external/business-agent-handoff.md)、[Benchmark 交付](../external/benchmark-handoff.md)和 [Harness 仓库](../external/harness-repository-handoff.md)。联调时对照[完整终态样例](reference/business-trace-v2.example.json)和[协议校验](../../backend/rsi_platform/protocols/trace.py)。

## 标准业务 HTTP

业务执行完整流程，包括前处理、Runtime 和后处理。请求使用 JSON，按登记的环境变量提供 Bearer 凭据。双方约定并发、超时和数据保留时间。

| 接口 | 约定 |
| --- | --- |
| `GET /v1/capabilities` | 返回实际运行时、Harness 归属、上传格式、证据阶段和 Trace 格式。有活动版本时提供完整 SHA。 |
| `POST /v1/runs` | 仅传 `request_id`、`task` 和 `harness_bundle`。`task` 是题目的 `public`。接单后可返回 202 和 `{request_id, state}`。 |
| `GET /v1/runs/{request_id}` | 排队和运行时返回 `queued` 或 `running`，终态一次返回结果、回执、Trace 和错误信息。 |
| `GET /v1/runs/{request_id}/artifacts/{artifact_id}` | 从同一业务服务获取附件原始字节。 |

`request_id` 为 64 位小写十六进制。相同 ID 和载荷重发时返回已有状态或结果，载荷不同返回 409。接单时持久化请求，避免网络重试触发重复业务操作。

### 能力响应

```json
{
  "runtime": {
    "agent_id": "invoice-service", "business_revision": "invoice.v1",
    "runtime_id": "invoice.opencode", "family": "opencode", "runtime_version": "1.18.32",
    "artifact_digest": "0000000000000000000000000000000000000000000000000000000000000000"
  },
  "git_harness": {"business_id": "invoice-service", "harness_id": "invoice"},
  "active_harness": {"git_commit": "0123456789abcdef0123456789abcdef01234567"},
  "business_versions": {
    "code_commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "data_version": "invoices-snapshot-01",
    "model": {"id": "invoice-model", "version": "deployment-01"}
  },
  "evidence_stage": "native",
  "harness_bundle_format": "rsi.git-harness-upload.v1",
  "trace_format": "rsi.business-trace.v2"
}
```

示例摘要和 SHA 需替换为实际制品和提交。`business_versions` 可省略，省略后平台无法验证这些版本。声明时填写业务代码的完整 SHA，无法固定数据版本时填 `null`，模型版本可选。成功和可计分失败的回执必须与声明一致。

### 请求体和候选文件

`harness_bundle` 包含以下字段。接收器在请求专用目录恢复原生文件，通过[加载校验](../../backend/rsi_platform/receiver/)后交给目标运行时。

| 字段 | 说明 |
| --- | --- |
| `format`、`reference` | 格式同能力响应。引用包含 `git_commit`、`candidate_id`、`bundle_digest`，有分支或 tag 时附 `git_ref`。 |
| `manifest` | 平台生成的完整内部清单，包含 Runtime、资源、候选和来源。`bundle_digest` 对应该清单。 |
| `files` | 相对路径到 UTF-8 文件内容的映射。Git 根目录的 `AGENTS.md` 在协议中为 `project/AGENTS.md`。 |
| `baseline_delta` | 变更路径对应的旧内容，新增文件填 `null`。 |

## 终态与四类 Trace 数据

业务完整返回答案即为 `completed`，答案正确性由评分器判定。其他终态为 `failed`、`cancelled`、`interrupted`，仍保留已有证据。

### 1. 运行记录和加载回执

| 字段 | 约束 |
| --- | --- |
| `request_id`、`state` | 与原请求关联，标明终态。 |
| `output`、`error` | 成功返回 `{media_type, content}` 和 `null`。失败返回 `null` 和 `{code, message, span_id}`，无法定位阶段时用根 span。 |
| `receipt` | 成功或已激活候选时返回，未激活时为 `null`。包含请求和候选 ID、Git 引用、`native_digest`、`bundle_digest`、`session_id`、`binding`、`runtime_lock`、`activation_evidence`，按声明附业务版本。无原生会话时会话 ID 为 `null`。 |
| `receipt.activation_evidence` | 原生加载使用 `kind=native_resources_loaded`，包含请求和会话 ID、`stage`、`tree_digest`、按资源 ID 记录的 `observations`，每个值为 `{kind, digest}`。 |
| `usage` | 可选，汇总目标 Agent 的真实用量。缺失计数用 `null`，不混入反思或评分调用。 |

`trace` 采用 `rsi.business-trace.v2`，包含 `format`、`request_id`、`trace_id` 和下列字段。没有事件或附件时使用空数组。

- `spans` 记录 `span_id`、`parent_span_id`、`kind`、`name`、起止时间和状态。唯一根节点为 `business`，父 ID 为 `null`。可附 `attributes`。中断且结束时间未知时 `ended_at` 为 `null`。
- `events` 按唯一递增整数 `seq` 排序，记录带时区的 RFC 3339 时间 `at`、`span_id`、`type` 和对象 `data`。
- `coverage` 固定为 `run`、`model`、`execution`、`artifacts`。各项 `status` 取 `captured`、`not_applicable`、`partial` 或 `unavailable`，后两种附具体 `reason`。
- `activation` 等于回执的 `activation_evidence`，无回执时为 `null`。`attachments` 列出可取附件，可选 `extensions` 保存命名空间内的原生扩展。

**Content** 统一表示输入、输出和阶段内容。`kind=inline` 携带 JSON `value`，`artifact` 携带 `artifact_id`。`redacted` 与 `unavailable` 写明 `reason`，脱敏内容可提供 `preview`。最终可评分答案使用内联内容或可取附件。

### 2. 模型调用

每次尝试单独生成 `call_id`。`call.request` 和 `call.result` 的 `call_id`、`kind=model`、`target` 一致。重试用 `retry_of` 指向上次调用。

- 请求记录 `provider`、`model`、`input`、实际 `parameters`。内联输入按实际情况保留有序 `messages`、独立 `instructions`、`tools` 和 `context_refs`。工具记录名称、描述及 `input_schema`，上下文引用提供 `kind` 和 `id`。
- 结果记录 `state`、`duration_ms`、`usage`，以及成功的 `output` 或失败的 `error`。保留可得的 `finish_reason`，流式响应合为一条结果。`usage` 包含 `input_tokens`、`output_tokens`、`total_tokens`，未知时允许为空。
- 输出可含 `text`、`structured`、`tool_calls`。工具调用保留名称、原始参数和可得的 `tool_call_id`。工具结果消息沿用该 ID。

### 3. 执行事件

| 事件 | `data` 内容 |
| --- | --- |
| `step.input`、`step.output` | 前处理、路由、校验和后处理的 `content`。 |
| `runtime.started` | `runtime_id`、`family`、`runtime_version`，按实际附会话、父会话和 Agent ID。 |
| `call.request`、`call.result` | `kind` 为 `tool` 或 `external_io`，按调用 ID 和目标配对。记录实际输入、参数、状态、耗时与输出或错误。关联模型时附 `requested_by_call_id` 和可得的 `tool_call_id`。 |
| `harness.used` | 实际使用的 `resource_id`、`kind`、`digest`，与加载观察对齐。有对应调用时附 `call_id`。 |
| `message.recorded` | 可选。原生会话和消息 ID、`role`、有序 `parts`，可附 `message_index`。 |

### 4. 产物与变更

附件含本次唯一的 `artifact_id`、`media_type`、`size_bytes`、原始字节的 `sha256`，以及同服务下载路径 `uri` 或内联 `content_b64`，二选一。结果 JSON 和单附件各限 32,000,000 字节，附件合计限 64,000,000 字节，内联单件限 256,000 字节。

`artifact.changed` 记录 `action`（`created`、`modified`、`deleted`、`moved`）与 `target`，可附 `call_id`、`before_ref`、`after_ref` 或 `diff_artifact_id`。

## Benchmark 快照与评分

[交付格式和题例](../external/benchmark-handoff.md) · [HTTP 导出与评分 OpenAPI](reference/benchmark.openapi.yaml) · [快照实现](../../backend/rsi_platform/integrations/benchmarks/snapshot.py)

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

`[evidence."<id>@<version>"]` 登记 `kind` 和 `source`，可填 `business` 和 `expected_digest`。`json@v1` 读取 `{"schema":"rsi.evidence.v1","kind":"expert_guidance","items":[...]}`，条目为对象。实验用 `evidence` 数组选择，锁保存身份与摘要，回放从归档读取。

插件声明必需和可选类型，沙箱按 `ref` 和序号读取条目。仅依赖历史证据的 `EvidenceAnalysis` 需要显式 Git 基线和可核对的运行时身份，结果限于提案。[能力边界](architecture.md#后续维护边界)
