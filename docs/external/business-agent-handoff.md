# 业务 Agent 测试接口

平台通过 HTTP 发送一条公开题目和一套候选 Harness，业务端在隔离目录加载候选，运行完整业务流程，返回结果和证据。请提供测试根地址、鉴权方式、超时与并发上限、一份脱敏终态样例。不同路径或字段需要双方先对接适配器。

## 标准业务 HTTP

业务执行完整流程，包括前处理、Runtime 和后处理。请求使用 JSON。**业务鉴权待确认**。当前 HTTP 适配器配置 `token_env` 后读取非空环境变量，发送 `Authorization: Bearer …`。省略时不发该头。若网关要求其他认证方式，请先对齐适配方案。

| 接口 | 约定 |
| --- | --- |
| `GET /v1/capabilities` | 仅独立固定题包使用。返回实际运行时、Harness 归属、上传格式、证据阶段和 Trace 格式。有活动版本时提供完整 SHA。 |
| `POST /v1/runs` | 仅传 `request_id`、`task` 和 `harness_bundle`。`task` 是题目的 `public`。接单后可返回 202 和 `{request_id, state}`。 |
| `GET /v1/runs/{request_id}` | 排队和运行时返回 `queued` 或 `running`，终态一次返回结果、回执、Trace 和错误信息。 |
| `GET /v1/runs/{request_id}/artifacts/{artifact_id}` | 从同一业务服务获取附件原始字节。 |

`request_id` 为 64 位小写十六进制。相同 ID 和载荷重发时返回已有状态或结果，载荷不同返回 409。接单时持久化请求，避免网络重试触发重复业务操作。

### Workflow 按指定版本执行

每次 `POST /v1/runs` 均带当前题目的来源版本，例如 `X-Platform-Version-Id: 105`。同一实验的所有请求共用该版本，不同实验可以并发请求其他版本。网关需透传请求头。版本属于请求，不能把它用于切换服务进程的全局环境。

Workflow 的任务体只有一个 `question` 字符串，例如 `{"question":"查询 A 组第 400 圈放电容量并计算平均保持率。"}`。题面不附带原始查询结果、标准答案或评分项。业务端自行检索记录及规程。`harness_bundle.files` 只用于传输本次试跑的组件文件，返回结果仍可包含图片、HTML 和其他附件。

1. 业务 Agent 按该 ID 从业务数据管理服务读取环境。联调使用模拟的 `GET /v1/platform-versions/{version_id}`，正式接口由业务侧约定。RSI 无需配置业务数据管理服务的地址或凭据，也不会查询业务当前版本。
2. 业务端加载对应代码、业务模型、知识库和数据库快照，验证本次上传的 Harness 与运行时兼容。基线和候选都使用此次上传内容，覆盖历史 Harness。版本不可用时返回 409，禁止回退。重试同一请求时，版本、题目和候选必须一致。
3. 成功或已激活且可计分的终态，在 `receipt.version_id` 中返回实际加载的整数 ID。RSI 核对该题的版本、候选 ID 和原生内容摘要。回执缺失或不一致时不计分。状态及附件仍按 `request_id` 读取。

[端到端测试](../../tests/e2e/platform_version.py) 中，Workflow 保存三个版本共五题，业务 Agent 仅执行所选版本 105 的三题。基线、候选与回放使用同一环境。

### 独立固定题包的能力响应

以下约定供未使用 Workflow 的固定题包使用。此时由业务 Agent 提供当前运行环境。

```json
{
  "version_id": 105,
  "runtime": {
    "agent_id": "invoice-service", "business_revision": "invoice.v1",
    "runtime_id": "invoice.opencode", "family": "opencode", "runtime_version": "1.18.32",
    "artifact_digest": "0000000000000000000000000000000000000000000000000000000000000000"
  },
  "git_harness": {"business_id": "invoice-service", "harness_id": "invoice"},
  "active_harness": {"git_commit": "0123456789abcdef0123456789abcdef01234567", "dirty": false},
  "evidence_stage": "native",
  "harness_bundle_format": "rsi.harness-upload.v2",
  "trace_format": "rsi.business-trace.v2"
}
```

`active_harness.dirty` 必须为布尔值。为真时平台拒绝在未保存的环境下开跑。旧接口未返回此字段时仍可用，平台无法判断其工作区状态。请按启动时实际加载的 SHA 检查 HEAD 偏移、暂存、未暂存和未跟踪的文件。

### 请求体和候选文件

`harness_bundle` 包含以下字段。接收器在请求专用目录恢复原生文件，校验候选标识和文件摘要后交给目标运行时。请保持各次请求相互隔离，避免覆盖常驻服务的 Harness。

| 字段 | 说明 |
| --- | --- |
| `format` | 与能力响应一致，使用 `rsi.harness-upload.v2`。 |
| `manifest` | 包含运行时、资源、候选和来源。用 `manifest.candidate.candidate_id` 与 `manifest.candidate.native_digest` 校验身份和内容。 |
| `files` | 相对路径到 UTF-8 文件内容的映射。Git 根目录的 `AGENTS.md` 在协议中为 `project/AGENTS.md`。 |
| `baseline_delta` | 变更路径对应的旧内容，新增文件填 `null`。 |

试跑接收器 `restore_execution_upload` 返回候选和原生组件包。运行时 span 的 attributes 记录 `candidate_id`、`runtime_id` 和 `session_id`。正式发布仍使用 Git 标签。

联调新增 Skill 时，请分别验证基线和候选。基线中预留的路径没有文件，候选可能新增一份 `SKILL.md`。确认业务加载器会读取该路径，记录加载观察，实际调用时再报 `harness.used`。若仅支持固定清单，请先限定为优化已有 Skill。

## 终态与四类 Trace 数据

业务完整返回答案即为 `completed`，答案正确性由评分器判定。其他终态为 `failed`、`cancelled`、`interrupted`，仍保留已有证据。

### 1. 运行记录和加载回执

| 字段 | 约束 |
| --- | --- |
| `request_id`、`state` | 与原请求关联，标明终态。 |
| `output`、`error` | 成功返回 `{media_type, content}` 和 `null`。失败返回 `null` 和 `{code, message, span_id}`，无法定位阶段时用根 span。 |
| `receipt` | 成功或已激活候选时返回，未激活时为 `null`。包含请求和候选 ID、`native_digest`、`session_id`、`binding`、`runtime_lock`、`activation_evidence`，按声明附业务版本。无原生会话时会话 ID 为 `null`。 |
| `receipt.activation_evidence` | 原生加载使用 `kind=native_resources_loaded`，包含请求和会话 ID、`stage`、`tree_digest`、按资源 ID 记录的 `observations`，每个值为 `{kind, digest}`。 |
| `usage` | 使用 RRSI 时须提供 `usage.total_tokens`，其他情况可省略用量。仅统计目标 Agent 的调用，未知计数填 `null`。 |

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
| `runtime.started` | `runtime_id`、`family`、`runtime_version`，按实际附会话、父会话和 Agent ID。若以此事件代替运行时 span 属性核对身份，还须携带与回执一致的候选 ID（`candidate_id`）和会话 ID。 |
| `call.request`、`call.result` | `kind` 为 `tool` 或 `external_io`，按调用 ID 和目标配对。记录实际输入、参数、状态、耗时与输出或错误。关联模型时附 `requested_by_call_id` 和可得的 `tool_call_id`。 |
| `harness.used` | 实际使用的 `resource_id`、`kind`、`digest`，与加载观察对齐。有对应调用时附 `call_id`。 |
| `message.recorded` | 可选。原生会话和消息 ID、`role`、有序 `parts`，可附 `message_index`。 |

### 4. 产物与变更

附件含本次唯一的 `artifact_id`、`media_type`、`size_bytes`、原始字节的 `sha256`，以及同服务下载路径 `uri` 或内联 `content_b64`，二选一。结果 JSON 和单附件各限 32,000,000 字节，附件合计限 64,000,000 字节，内联单件限 256,000 字节。

`artifact.changed` 记录 `action`（`created`、`modified`、`deleted`、`moved`）与 `target`，可附 `call_id`、`before_ref`、`after_ref` 或 `diff_artifact_id`。
