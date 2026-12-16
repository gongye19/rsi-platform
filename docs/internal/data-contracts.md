# 实验数据契约

本文供平台开发和联调使用。业务交付规范可以单独转发给接入方。 [业务 Agent 交付规范](../external/business-agent-handoff.md) · [Benchmark 交付规范](../external/benchmark-handoff.md) · [Harness 仓库接入规范](../external/harness-repository-handoff.md)

## 标准业务 HTTP

平台调用业务完整任务，包含前处理、内部 Runtime 与后处理。对接既有 API 时，连接器负责把来源转换为平台终态。现行标准 HTTP 契约如下。

平台调用可访问的 HTTP(S) 地址，当前支持通过环境变量配置 Bearer 凭据。业务提交时约定单任务超时、并发量、请求大小和结果保留时间。实验入口可以复用既有业务逻辑，由入口把任务和候选加载上下文交给同一条业务流水线。

| 接口 | 请求与返回 | 行为 |
| --- | --- | --- |
| `GET /v1/capabilities` | 返回 `runtime`、`evidence_stage`、`git_harness`、`harness_bundle_format` 和 `trace_format`。通过 `business_versions` 声明实际业务代码、数据和模型版本。有已激活版本时返回 `active_harness.git_commit`。 | `runtime` 锁定实际运行时。平台使用活动 Harness SHA 作为默认实验基线，实验显式选定基线时保留两个 SHA。 |
| `POST /v1/runs` | `{request_id, task, harness_bundle}`。接单后可返回 `202` 和 `{request_id, state}` | `task` 是业务的公开输入对象。执行完整业务流程，把候选写在本次请求的独立目录，并在目标 runtime 阶段加载。 |
| `GET /v1/runs/{request_id}` | 返回 `request_id` 和 `state`。完成时一次返回 `output`、`receipt`、整条 `trace` 和可用的 `usage`。 | 运行中返回轻量状态。终态说明输出、证据和产物清单是否齐全。失败时也提供已记录的 trace 和对应错误阶段。 |

`request_id` 由平台生成，当前为 64 位小写十六进制。相同 ID 和相同载荷重试应返回原状态或原结果。同一 ID 对应不同载荷时返回 `409`。平台会在部分暂时性错误后重试，业务应在接单时保存请求与状态，避免执行两次。业务运行失败与业务成功返回错误答案是两种状态。前者进入执行诊断，后者由 Benchmark 正常评分。

能力响应示例。`artifact_digest` 是实际部署发行物的 SHA-256 指纹。平台将其写入实验锁，并核对正式发布记录或已有完整 Git 清单中的摘要。精简 Git 清单声明运行时家族和精确版本。直接交付统一记录时声明 `rsi.business-trace.v2`。沿用旧响应的接入声明其实际格式，由入站适配器完成映射。

```json
{
  "runtime": {
    "agent_id": "invoice-service",
    "business_revision": "invoice.v1",
    "runtime_id": "invoice.opencode",
    "family": "opencode",
    "runtime_version": "1.18.31",
    "artifact_digest": "0000000000000000000000000000000000000000000000000000000000000000"
  },
  "evidence_stage": "native",
  "git_harness": {
    "business_id": "invoice-service",
    "harness_id": "invoice"
  },
  "active_harness": {
    "git_commit": "0123456789abcdef0123456789abcdef01234567"
  },
  "business_versions": {
    "code_commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "data_version": "invoices-snapshot-01",
    "model": {"id": "invoice-model", "version": "deployment-01"}
  },
  "harness_bundle_format": "rsi.git-harness-upload.v1",
  "trace_format": "rsi.business-trace.v2"
}
```

`business_versions.code_commit` 是部署代码的完整小写 Git SHA。`data_version` 是实际使用的数据集或快照标识，业务没有独立数据源或快照无法固定时填 `null`。`model.id` 是实际执行的模型 ID，有部署版本时再填 `model.version`。旧接收器可以省略整个 `business_versions`，实验锁只记录业务已提供的版本。接收器声明后，需要在成功试跑的 `receipt.business_versions` 报告本次执行使用的同一组字段。平台归档回执并核对锁定版本，发现不一致就记录失败并中止本轮实验。可计作评分结果的业务失败也须有匹配的版本回执。

### 请求体和候选文件

`POST /v1/runs` 使用 `Content-Type: application/json`，如启用鉴权则带 `Authorization: Bearer <token>`。请求体固定为三个字段。

| 字段 | 类型 | 来源与用途 |
| --- | --- | --- |
| `request_id` | 64 位小写十六进制字符串 | 平台为本次执行生成。重试保持原值；业务按请求 ID 和请求体做幂等。 |
| `task` | JSON 对象 | Benchmark 该条样本的 `public` 原样传递。通用字段 `question` 是任务描述，其余按业务输入协议约定，例如表格、文档或数据集的测试引用。 |
| `harness_bundle` | JSON 对象 | 平台从本轮本地 Git 按 SHA 读出的完整候选。业务在本请求的临时目录还原原生文件，由目标 runtime 阶段加载。 |

```json
{
  "request_id": "1111111111111111111111111111111111111111111111111111111111111111",
  "task": {
    "question": "这张发票的应付金额是多少？",
    "quantity": 11,
    "unit_price_cents": 140,
    "adjustment_cents": 75
  },
  "harness_bundle": {
    "format": "rsi.git-harness-upload.v1",
    "reference": {
      "git_ref": "refs/heads/experiments/invoice-service/invoice/runs/invoice-01",
      "git_commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "candidate_id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      "bundle_digest": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
    },
    "manifest": {},
    "files": {"project/AGENTS.md": "金额以美分计算，扣除调整额后用 USD 格式输出。"},
    "baseline_delta": {"project/AGENTS.md": "返回应付金额。"}
  }
}
```

示例中用空对象展示 `manifest` 的位置，实际请求填平台生成的完整内部候选清单，包括 runtime、资源索引、候选记录和来源。`files` 为全量 UTF-8 原生文件，键为相对路径。`baseline_delta` 的值是变更路径的旧内容，新增文件的旧内容用 `null`。`bundle_digest` 对应完整内部清单的摘要。接收校验会核对候选身份、文件以及变更是否符合该候选的选择范围。算法、参考答案和评分由平台内部管理。 [Git 版本规则](runbook.md#git-仓库与版本规则) · [请求校验代码](../../backend/rsi_platform/protocols/trace.py)

正式运行可走业务原有入口，使用业务本地已激活的发布版本。

## 终态与四类 Trace 数据

平台终态用 `rsi.business-trace.v2` 表示运行记录、模型调用、执行事件、产物与变更。一次终态响应携带完整证据和附件索引。旧源可在业务侧或平台连接器完成转换。 [完整终态 JSON 示例](reference/business-trace-v2.example.json) · [标准 HTTP 接收接口](../../backend/rsi_platform/receiver/)

「必填」表示键始终出现，允许为空时表内明示。「条件」表示发生相应活动或取得对应原生数据时填写。「可选」表示可供诊断和回看。活动未发生时数组返回 `[]`，覆盖状态按实际情况填写。

### 1. 运行记录与 Trace 外层

| 字段 | 类型 | 约束与含义 |
| --- | --- | --- |
| `request_id` | string | 必填。平台生成的 64 位小写十六进制 ID，与提交请求一致。平台从原请求归档公开 `task`，业务无需在响应里重复。 |
| `state` | string | 必填。终态为 `completed`、`failed`、`cancelled` 或 `interrupted`。业务完整交付答案时为 `completed`，答案对错由 Benchmark 判定。 |
| `output` | object 或 null | 必填。成功时为 `{media_type, content}`，保存**最终业务答案**。文字或结构化 JSON 可以内联；文件型答案引用附件。其它终态为 `null`，已有中间产物仍保留。 |
| `output.media_type` | string | 有输出时必填。最终结果的媒体类型，例如 `text/plain`、`application/json` 或 `text/csv`。 |
| `output.content` | Content | 有输出时必填。见下面的内容表示。 |
| `error` | object 或 null | 必填。成功时为 `null`，其它终态为 `{code, message, span_id}`。分别填稳定错误码、可共享描述、出错阶段 ID。只能定位到整次运行时用根 span。 |
| `receipt` | object 或 null | 必填。成功时交付实际加载回执。失败且已激活候选时也返回回执，未激活时填 `null`。 |
| `trace` | object | 必填。包含下表的 Trace 字段。 |
| `usage` | object | 可选。从该次目标 Agent 的模型调用汇总 token。用量缺失时对应计数为 `null`，保留逐次用量作为依据。 |

#### 加载回执

| `receipt` 内字段 | 类型 | 约束与含义 |
| --- | --- | --- |
| `request_id`、`candidate_id` | string | 必填。对应本次请求和实际激活的候选。候选 ID 来自平台发出的 Bundle。 |
| `git_commit`、`git_ref` | string | commit 必填，记录完整 Git SHA。有分支或 tag 引用时附 `git_ref`。 |
| `native_digest`、`bundle_digest` | string | 必填。候选原生内容摘要和交付 Bundle 摘要，均使用已有 Bundle 规则生成。 |
| `session_id` | string 或 null | 必填。填实际原生会话 ID。无会话概念的 Harness 填 `null`，仍用 `request_id` 关联执行。 |
| `binding` | object | 必填。使用候选锁定的绑定。包含业务 `agent_id`、`business_revision`，执行入口 `runtime_id`、`family`、`runtime_version`，以及 `protocol`、`catalog_revision`、`slot`。 |
| `runtime_lock` | object | 必填。记录实际 Runtime 的 `family`、`version`、启动 `profile`、`source_commit`、`catalog_revision`、发行物 `artifact_digest`，与平台发出的锁一致。 |
| `business_versions` | object | 条件。能力响应声明过该字段时，在回执中记录本次实际使用的代码、数据和模型版本。 |
| `activation_evidence` | object | 必填。含 `kind`（原生 Bundle 使用 `native_resources_loaded`）、`request_id`、`session_id`、`stage`、`tree_digest`、`observations`。 `observations` 以实际资源 ID 为键，值为 `{kind, digest}`。 |

#### Trace 与共用结构

| 字段 | 类型 | 约束与含义 |
| --- | --- | --- |
| `trace.format`、`trace.request_id`、`trace.trace_id` | string | 必填。分别是固定版本、当前请求 ID、该请求下稳定的 Trace ID。 |
| `trace.spans[]` | array of objects | 必填。每条 span 有 `span_id`、`parent_span_id`、`kind`、`name`、`started_at`、`ended_at`、`status`。唯一根 span 的 `kind` 为 `business`、`parent_span_id` 为 `null`。阶段状态可用 `completed`、`failed`、`skipped`、`cancelled`、`interrupted`，中断且无结束时间时 `ended_at` 为 `null`。可选 `attributes` 记录原生 Runtime 及会话标识。 |
| `trace.events[]` | array of objects | 必填。每条有整数 `seq`、时间 `at`、所属 `span_id`、`type`、对象 `data`。`seq` 唯一递增，时间用带时区的 RFC 3339。 |
| `trace.attachments[]` | array of objects | 必填。附件清单见第 4 类。没有附件时为 `[]`。 |
| `trace.coverage` | object | 必填。固定键为 `run`、`model`、`execution`、`artifacts`。每项有 `status`，取 `captured`、`not_applicable`、`partial` 或 `unavailable`。后两种填写 `reason` 说明原因和受影响范围。 |
| `trace.activation` | object 或 null | 必填。有回执时等于 `receipt.activation_evidence`，否则填 `null`。 |
| `trace.extensions` | object | 可选。按业务或 Harness 命名空间存放原生扩展。 |

`Content` 用于最终答案、调用输入输出和阶段内容。

| `kind` | 字段 |
| --- | --- |
| `inline` | `value` 为可直接读取的 JSON 值，例如字符串、对象或数组。 |
| `artifact` | `artifact_id` 引用本次 `trace.attachments` 中实际可取得的内容。 |
| `redacted` | `reason` 写明受限范围和原因。可选 `preview` 为允许分享的内容。 |
| `unavailable` | `reason` 写明预期内容为何取不到。 |

### 2. 模型调用

调用的位置为 `trace.events`。请求为 `type: call.request`，结果为 `type: call.result`，两条事件的 `data.kind` 都为 `model`。每次实际尝试使用一个 `call_id`。

| `data` 字段 | 类型 | 约束与含义 |
| --- | --- | --- |
| `call_id`、`kind`、`target` | string | 请求和结果必填且相同。分别标识尝试、调用类别和实际目标。 |
| `provider`、`model` | string | 请求必填。填写真实模型提供方和实际模型标识。 |
| `input` | Content | 请求必填。内联时 `value` 为对象，按实际请求记录 `messages`（有序角色和内容）、`instructions`（独立传送的指令）、`tools`（启用的名称、描述和输入 Schema）及适用的 `context_refs`（服务端上下文引用）。文本和多模态内容均可保留为有序内容块。 |
| `parameters` | object | 请求必填。记录实际生效的调用参数，例如 `temperature`、`max_output_tokens`、`tool_choice`。无显式参数时用 `{}`。 |
| `retry_of` | string | 条件。重试时为前一次尝试的 `call_id`。 |
| `state`、`duration_ms` | string、number | 结果必填。状态为 `completed`、`failed`、`cancelled` 或 `interrupted`，耗时以毫秒表示。 |
| `output` / `error` | Content / object | 结果按状态交付。成功时 `output` 记录实际文本、结构化结果或 `tool_calls`。工具请求至少有名称、实际参数及模型提供的工具调用 ID。失败时 `error` 至少有 `code`、`message`。 |
| `finish_reason` | string | 条件。Provider 返回结束原因时保存原生值，例如自然结束、工具请求或长度上限。 |
| `usage` | object 或 null | 模型结果必填。记录 `input_tokens`、`output_tokens`、`total_tokens`，无用量数据时为 `null`，单项不可得时对应计数为 `null`。由模型边界采集实际计数，和评分器或优化器的调用分开。 |

| 模型内联内容 | 子字段 |
| --- | --- |
| `input.value.messages[]` | `role` 和 `content`。`role` 记录实际角色，例如 `system`、`developer`、`user`、`assistant`、`tool`。`content` 使用该请求实际提供的文本、结构化内容或有序内容块。工具结果消息在有原生 ID 时带 `tool_call_id`。 |
| `input.value.instructions` | 独立于消息传送的指令，使用文本或有序内容块。指令已在消息中时保留原有位置。 |
| `input.value.tools[]` | `name`、实际可见的 `description` 和 `input_schema`。只保存该调用实际启用的工具。 |
| `input.value.context_refs[]` | `kind`、`id`，标明上下文引用类型与实际值，例如 `{"kind":"previous_response_id","id":"resp_01"}`。 |
| `output.value` | 可含 `text`、`structured` 或 `tool_calls`，按实际返回填写。`tool_calls[]` 含 `name`、`arguments` 及可得的 `tool_call_id`。`arguments` 保留模型发出的 JSON，解析失败时保留原始字符串供诊断。 |

上述模型子字段按实际发送和返回的形态填写。例如某个模型请求只使用服务端上下文引用时，该条可没有本地 `messages`。若响应以流交付，则合并为完整可观测输出后落一条结果。

### 3. 执行事件

| `type` | `data` 字段与条件 |
| --- | --- |
| `step.input` / `step.output` | 前处理、路由、业务校验或后处理产生有用信息时记录。必有 `content`，包含实际输入、选择或结果。执行阶段和状态通过 `span_id` 关联。 |
| `runtime.started` | 进入目标 Runtime 或业务可见子 Agent 时记录。必有 `runtime_id`、`family`、`runtime_version`，按原生能力附 `session_id`、`parent_session_id`、`agent_id`。 |
| `call.request` / `call.result` | 工具或外部调用发生时记录。配对字段为 `call_id`、`kind`（`tool` 或 `external_io`）、`target`。请求含实际 `input` 和适用的 `parameters`。结果含 `state`、`duration_ms`、实际 `output` 或 `error`。来自模型时附 `requested_by_call_id`，有原生工具调用 ID 时附 `tool_call_id`。重试带 `retry_of`。 |
| `harness.used` | 已登记优化目标有实际使用证据时记录。必有 `resource_id`、`kind`、`digest`，有相关调用时附 `call_id`。资源 ID 与回执 `observations` 对齐。 |
| `message.recorded` | 可选原生会话补充。字段为 `session_id`、`message_id`、`role`、有序 `parts`，可附 `message_index`。 |

工具与外部调用的输入输出沿用 Content。记录执行器实际收到的参数和返回给下一步的结果，大内容通过附件提供。任务没有用到的动作无需构造空事件。

### 4. 产物与变更

| 字段 | 类型 | 约束与含义 |
| --- | --- | --- |
| `attachments[].artifact_id` | string | 每个附件必填，在一次 Trace 内唯一。最终输出和产生该附件的事件都可引用它。 |
| `attachments[].media_type` | string | 必填。文件的实际媒体类型。 |
| `attachments[].size_bytes` | integer | 必填。实际文件的字节长度。 |
| `attachments[].sha256` | string | 必填。对实际文件字节计算的 64 位小写 SHA-256。 |
| `attachments[].uri` / `attachments[].content_b64` | string | 二选一。前者是同一业务服务的 `/v1/runs/{request_id}/artifacts/{artifact_id}`，后者为小附件的 Base64 内容。 |
| `artifact.changed` | event | 已有关键变更记录时交付。`data` 含 `action`（`created`、`modified`、`deleted`、`moved`）、`target`（文件路径或对象标识）；可附来源 `call_id`、变更前 `before_ref`、变更后 `after_ref` 或指向附件的 `diff_artifact_id`。前后引用可使用附件 ID 或已有的可解析版本引用。来源阶段用事件的 `span_id` 关联。 |

最终答案直接交付文件时，顶层输出可指向研究答复附件。附件内容随清单内联或由附件接口交付。

```json
{
  "output": {
    "media_type": "application/json",
    "content": {"kind": "artifact", "artifact_id": "research-answer"}
  }
}
```

普通事件内联返回。附件可用 `content_b64` 或同一业务服务的 `/v1/runs/{request_id}/artifacts/{artifact_id}`。业务声明媒体类型、字节数和 SHA-256，平台获取后按摘要归档。单个结果 JSON 和单附件分别上限 32,000,000 字节，同次运行附件合计上限 64,000,000 字节，内联附件单件最多 256,000 字节。无可取证字段时用 `coverage` 标明范围和原因。 [发票业务复验](../../tests/e2e/opencode_startup.py)

## Benchmark 快照与评分

题包可从目录或带鉴权的 HTTP 导出导入。目录包含 `benchmark.json` 和两份 UTF-8 JSONL。HTTP 使用 `GET /v1/benchmarks/{benchmark_id}/versions/{version}`，同一次响应包含 `manifest` 和 `cases.{train,val}`，平台按响应中的顺序冻结题目。远程服务用 HTTPS，访问私有参考时使用具有导出权限的凭据。单次响应最大 32,000,000 字节。评分可使用本地规则，或由平台调用锁定的 HTTP 评分器。 [详细 HTTP 接口](reference/benchmark.openapi.yaml) · [导入命令](runbook.md#登记-benchmark)

| 字段 | 内容 |
| --- | --- |
| `format`、`benchmark_id`、`version` | `rsi.benchmark.v3` 和来源提供的题包身份。 |
| `splits.train`、`splits.val` | 各保存用例数 `count` 和 `sha256`。两组均非空，ID 和公开输入跨组独立。 |
| `input_schema`、`output_schema` | Draft 2020-12 JSON Schema。输入校验 `public`。输出有约束时按约定校验业务最终文本或解析后的 JSON。v2 转换后的输出 Schema 为 `{}`，按评分方法判断。 |
| `evaluator` | 评分器的 `id`、`version`、`digest`、`required_evidence` 和 `failure_policy`。HTTP 评分器还声明 `upstream` 的题包摘要、评分器摘要和分数类型。执行或采集异常归入实验错误。 |
| `fixtures`、`context` | 附加依赖的版本声明与题包上下文。Fixture 提供 `id`、`version`、`digest`，用例可用 `fixture_ids` 引用。依赖按业务运行环境预先准备。 |
| `dataset_digest` | 将两个分集的元数据、输入与输出 Schema、依赖声明规范化后计算得到。目录路径不纳入摘要。 |

用例包含 `id`、`split`、`public`、`expected`，可选 `tags`、`fixture_ids`。分集哈希覆盖每行完整用例的 RSI 规范 JSON 字节和换行，包含私有参考，保留行顺序。规范 JSON 使用 Python `json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)` 的 UTF-8 输出，遵循 Python 的数字序列化，例如 `1.0` 保留小数点。Evaluator 摘要覆盖该方法的语义版本和评分配置。整包摘要覆盖统一清单。平台重读时核对清单与用例摘要。跨语言导出也可以使用 v2 清单，由平台生成规范摘要。 [快照实现](../../backend/rsi_platform/integrations/benchmarks/snapshot.py) · [规范 JSON 摘要](../../backend/rsi_platform/protocols/model.py#L9)

### 平台评分

| 方法 | `expected` | 判分 |
| --- | --- | --- |
| `text_exact` | 字符串 | 去掉首尾空白后精确匹配。 |
| `json_exact` | JSON 对象或数组 | 比较解析后的 JSON 值，对象键顺序不影响结果。 |
| `json_fields` | 非空 JSON 对象 | 按匹配的顶层字段比例评分。 |
| `artifact_checks` | 非空列表，每项包含 `artifact_id`、`media_type`，可选 `sha256` | 按实际归档附件校验，返回匹配比例。 |
| `http` | `null` | 按已锁定的评分协议提交最终输出与所需证据，返回 0–1 分。参考答案保存在评分服务。 |

JSON 评分器版本 `2` 从答复中提取单个完整 JSON 对象或数组，支持前后解释和 Markdown 代码块。提取后的值按原有 Schema 和参考答案评分。多个同类型 JSON 答案、截断、重复键或非有限数值判为无有效答案。新导入的 `rsi.benchmark.v2` 题包默认使用此版本。已登记的题包保留锁定的评分器，升级评分规则时登记新的 Benchmark 版本。

每题评分关联试跑、用例 ID、候选和 Trace。训练集用于优化，验证集用于选优和平台验收。算法在搜索阶段可以按 `val` 分数选优。候选冻结后，平台对基线和候选各自重新试跑完整 `val`，账本以 `acceptance` 阶段记录，验收只使用这批独立试跑的分数，报告中标注 `validation_runs = "independent"`。两个阶段使用同一组验证题，因此验收排除了单次试跑噪声带来的选优偏差，但不等同于未参与选优的留出集。平台按已锁定的算法版本读取 Benchmark 适配器，校验分组及评分方法，并按声明交付数据。默认以完整 `val` 均分提高且逐题无回退为验收条件。重复运行的二值任务可以按与基线相比的正确次数差判定逐题变化，提升题数大于退步题数时通过验收。验收结论对应锁定的验证集。 [评分代码](../../backend/rsi_platform/integrations/benchmarks/graders/local.py) · [验收配置](runbook.md#gepa-014-的配置项) · [算法版本与适配](#原版算法能读取什么)

## 原版算法能读取什么

作者算法从评测回调取得声明允许的输入和反馈。平台将模型、工具、加载和业务事件按需转换，原始 Trace 和附件独立归档。算法清单中的 `[benchmark_adapter]` 声明分集、评分方法及可见性，`[trace]` 声明使用的事件。验证题私有参考由评分端保管。

### GEPA 0.1.4 的内部输入

该适配对应上游提交 `ce5b0d6e3d6af6c6dbec6de2c54536bbb961d309` 和 `author.gepa.v1`。原版接口要求命名文本候选、用例，以及按批次顺序对齐的输出和逐题分数。请求 `capture_traces` 时，适配器附加逐题轨迹，再按待更新组件构造反思样本。该开关只控制宿主从统一记录生成的算法输入。 [原版 GEPAAdapter](https://github.com/gepa-ai/gepa/blob/ce5b0d6e3d6af6c6dbec6de2c54536bbb961d309/src/gepa/core/adapter.py#L13)

业务模型由业务 Agent 配置，负责执行基线和候选。反思模型由实验的 `worker` 引用选择，负责读反馈并改写候选。两个角色可以指向同一个模型，基线和候选复用同一业务模型。使用可确定性评分的 Benchmark 时，平台直接按评分规则打分。 

| 阶段 | 必需 | 可选或可见性 |
| --- | --- | --- |
| 初始化 | 从候选取得 `{组件实例键: 当前文本}`，从锁定的 Benchmark 取得 `train` 和 `val` IDs。 | 平台提供候选和用例。 |
| `train` 评估 | 公开输入、业务最终输出和 Benchmark 分数，按用例顺序对齐。 | 有评分说明时提供经授权的 `reason`。 |
| `train` 反思 | 公开输入、可分享的最终输出或产物摘要、分数、目标 Runtime 的 Trace。对目标组件按真实消费点抽取使用证据、相关调用和中间结果。 | 可分享的逐项评分、错误原因和附件片段可作为补充。参考答案不进入 GEPA 投影。一题未使用该组件时，保留该题分数，只有明确相关的选择或跳过证据才用于反思。覆盖缺失的数据记录为未知。 |
| `val` 选优 | 暴露用例 ID 和逐题分数，适配器为原版输出槽位提供占位。 | 原始输出、评语、Trace 与参考资料留在平台。 |

下列映射只适用于当前登记的 **GEPA 0.1.4 × OpenCode 1.18.31**。证据属于业务 Trace 的通用 `harness.used` 事件，原生 `kind` 由 OpenCode 的 Harness 映射确定。

| 组件 | 从归档读取的生效证据 |
| --- | --- |
| `instructions_rules` · `project/AGENTS.md` | `model_system_text`，关联规则进入的有效模型请求，以及随后的动作与结果。 |
| `system_prompt` · `project/opencode.json` 的 `agent.<id>.prompt` | `named_agent_system_text`，对齐实际选中的 Agent、该 Prompt 进入的请求及下游步骤。 |
| `skills` · `skills/<id>/SKILL.md` 正文 | `model_skill_body`，对齐实际选用的 Skill、其正文被提供给模型的证据及随后动作。 |

GEPA 训练回调按 `resource_id` 从统一记录选择证据，每个组件优先保留使用事件、关联模型与工具调用、关键业务阶段，并在超过预算时标记截断。旧来源没有可定位组件使用证据时，仍可按实验配置给出已有的 Trace 片段。验证回调隐藏任务正文、结果、评语和 Trace。 [当前 GEPA 适配](../../backend/rsi_platform/integrations/optimizers/plugins/gepa/trace.py) · [当前评估入口](../../backend/rsi_platform/application/experiments/trials.py)

### RRSI v1

RRSI 搜索阶段只收到 `train` 用例。每次试跑交付分数、目标 Agent 总 token、可共享输出与 Trace。隔离 Worker 以候选和用例为单位重复试跑并调用原版 RRSI 的校准、分析、审查及选优。缺少真实用量的整组测量无效。平台在候选冻结后独立跑 `val`，按实验配置处理重复试跑和验收。FDAbench 的旧版接收器提供的 `model.summary` 也可以进入这份反馈。优化器保存 `frontier.json` 和 `edit-history.jsonl`。


## 证据快照

额外的优化输入在 `platform.toml` 的 `[evidence."<id>@<version>"]` 登记。每个快照声明 `kind` 和 `source`，可选 `business` 用于约束来源，`expected_digest` 用于核对事先发布的内容摘要。实验用 `evidence = ["<id>@<version>"]` 选择需要的快照。

本地 `json@v1` 接受 UTF-8 JSON 文件，外层为 `{"schema":"rsi.evidence.v1","kind":"expert_guidance","items":[...]}`，每条 `item` 为 JSON 对象。专家经验可以包含适用条件、操作规则和来源。历史 Trace 应由业务导出或适配为平台的业务终态，带上可用的执行证据。快照引用、类型、来源 Adapter 和内容摘要写入实验锁，文件归档到 `evidence/<digest>.json`。题目、参考答案与验收评分规则仍由 Benchmark 契约管理。

作者插件可以在版本清单的 `[evidence]` 中声明 `required` 和 `optional` 类型。带 `[benchmark_adapter]` 的算法可以把证据作为补充输入。以历史证据为主的算法登记至少一种必需证据，并使用 `EvidenceAnalysis` 入口。沙箱启动参数中的 `evidence` 列出各快照的 `ref`、`kind`、`adapter`、`digest` 和 `count`，作者适配器用 `evidence_item(ref, index)` 读取单条内容。没有声明该类型的插件会在预检拒绝这份输入。GEPA 和 RRSI 继续使用当前评分契约，专用插件可以按需声明并消费这些材料。

仅用历史证据生成候选时，实验须显式指定 Git 基线。目标 Runtime 从该基线清单解析，Runtime ID 来自与目标部署匹配的加载回执，或业务槽位登记的 `runtime_id`。完成过评分验收的历史实验回放时，从该轮运行目录按原摘要读取证据快照。
