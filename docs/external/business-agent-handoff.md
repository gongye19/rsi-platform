# 业务 Agent 实验接入需求

请提供一个可供实验平台调用的业务入口。平台会发送一条测试任务和一套候选 Harness（例如规则、Prompt、Skill 和相关配置）。业务在本次任务中加载这套 Harness，执行完整业务流程，再交回最终结果、候选加载回执和可取得的执行记录。

可以沿用现有接口的 URL、字段名和响应结构。请提供字段说明和真实调用样例，平台方会根据样例编写适配器。下文的接口名称和 JSON 仅作参考。

## 1. 业务入口要做什么

| 环节 | 业务需要支持 |
| --- | --- |
| 接收任务 | 接收平台给的请求 ID、业务任务输入、候选标识和候选 Harness。候选可按相对路径提交全量文件，也可使用双方约定的打包方式。 |
| 加载并执行 | 在本次任务独立的目录或上下文中加载候选。执行完整业务逻辑，包括前处理、OpenCode 等内部执行阶段、后处理和结果生成。并行试跑时，各请求加载各自的候选。 |
| 取得结果 | 短任务可以同步返回。长任务可以先返回任务 ID，再提供查询状态和结果的接口。结果、Trace 和附件通过同一个请求 ID 或可关联的运行 ID 串起来。请说明相同请求 ID 重试时的行为，以便平台避免重复执行。 |

### 请求参考

例如 `POST /experiment/run`，请求体可按业务输入约定扩展。

```json
{
  "requestId": "trial-001",
  "task": {"question": "汇总测试数据中各组的样本数量"},
  "harness": {
    "candidateId": "candidate-007",
    "files": {
      "AGENTS.md": "按组汇总样本数量，并给出数据来源。"
    }
  }
}
```

文件路径按业务的实际 Harness 目录约定。平台可以用不同的候选对同一条任务重复试跑。

## 2. 实验开跑前回报的业务版本

平台在预检和开跑时调用 `GET /v1/capabilities`，将业务实际使用的五项版本写入实验锁。

| 版本 | 响应字段 |
| --- | --- |
| 业务代码 | `business_versions.code_commit`，完整 Git SHA |
| 当前 Harness 组件 | `active_harness.git_commit`，整套原生文件的 Git SHA。有已激活版本时返回。 |
| 业务数据 | `business_versions.data_version`，数据集或快照标识。没有独立数据源或固定快照时填 `null`。 |
| 业务模型 | `business_versions.model.id`，有部署版本时也返回 `model.version` |
| OpenCode | `runtime.runtime_version`，另附实际运行制品的 `runtime.artifact_digest` |

接收器声明 `business_versions` 后，试跑回执要填写本次实际用到的同一组版本。平台核对版本后才会对试跑结果评分。Benchmark 和题内评分规则、进化算法、反思模型及候选验收配置由平台登记。 [完整响应样例](../internal/data-contracts.md#标准业务-http)

## 3. 每次运行要回传什么

| 数据 | 需要提供的信息 |
| --- | --- |
| **运行记录** | 请求或运行 ID、状态、最终业务结果或错误。成功时提供候选加载回执，说明实际加载的是哪套候选、由哪个 Runtime 加载、加载是否成功，以及可用于核对的文件摘要或运行证据。 |
| **模型调用** | 如已采集，提供模型标识、可共享的输入输出或引用、调用标识、状态，以及可得的耗时和用量。 |
| **执行事件** | 如已采集，提供关键业务步骤和工具调用，例如查表、查库、绘图的主要输入、结果和错误。能定位候选实际生效时，可提供相关证据，例如规则出现在有效模型请求中，或某个 Skill 被实际调用。 |
| **产物与变更** | 有报告、图表、表格等产物时，提供文件内容或平台可读取的引用。若评分依赖某个特定文件，请确保它可以按本次请求取到。 |

四类是信息分类，可以放在同一个运行响应里，也可以由已有接口分别提供。模型调用和执行事件按业务可观测范围交付；暂时取不到的信息请说明。首轮联调会确认所选组件的生效证据和评分所需产物。

### 成功返回参考

```json
{
  "requestId": "trial-001",
  "status": "completed",
  "result": {"groupA": 8, "groupB": 4},
  "harnessReceipt": {
    "loadedCandidateId": "candidate-007",
    "runtime": "opencode",
    "runtimeVersion": "1.18.31",
    "loadStatus": "loaded",
    "evidenceRef": "event-1"
  },
  "trace": {
    "modelCalls": [{"callId": "model-1", "model": "example-model", "status": "completed"}],
    "steps": [
      {"id": "event-1", "name": "load-harness", "status": "completed", "loadedFiles": ["AGENTS.md"]},
      {"id": "event-2", "name": "query-table", "status": "completed"}
    ]
  },
  "artifacts": []
}
```

加载回执以实际加载环节产生的版本、文件摘要或事件为依据。需要验证规则或 Skill 在任务中实际生效时，请给出对应的执行证据。执行失败时，返回请求 ID、失败状态、错误阶段与原因，以及已采集的记录。

## 4. 联调时请提供

- **接口说明和测试地址**。提供请求方式、鉴权方式、超时，以及同步返回或异步查询的方式。
- **现有 Harness 与环境信息**。提供业务部署版本、Runtime 的实际版本和加载阶段、现有 Harness 原生文件或已登记仓库的基线 Git tag／SHA。如能提供实际运行制品的指纹，请一并附上。
- **可复现的调用样例**。提供一份成功请求和响应、一份失败响应。如 Trace 或产物走独立接口，再附一份查询样例，注明用哪个 ID 和本次任务关联。

业务团队负责运行入口、候选加载和原始数据交付。平台团队根据接口样例实现数据映射，并负责派发实验、评测和优化。

## 5. 实际案例：OpenCode 发票核算

这个发票演示接入使用 **OpenCode 1.18.32**。业务先校验发票参数，在本次请求的临时目录加载 `project/AGENTS.md`，再由 OpenCode 调用 `invoice_lookup`，最后整理应付金额和交付附件。以下是实际验证运行的字段节选，长 ID 和部分字段已省略。

| 实际路由 | 请求或返回的主要字段 |
| --- | --- |
| `GET /v1/capabilities` | 返回当前 `runtime`、Harness 归属和 Trace 格式，已启用正式版本时也可提供活动 SHA。仓库内的发票 mock 提供 `business_versions` 扩展示例。 |
| `POST /v1/runs` | 接收 `request_id`、`task` 和 `harness_bundle`，异步接单。 |
| `GET /v1/runs/{request_id}` | 查询状态。终态返回业务输出、回执、Trace 和错误字段。 |
| `GET /v1/runs/{request_id}/artifacts/{artifact_id}` | 下载终态索引中列出的附件。 |

```json
{
  "request_id": "3aff394d…",
  "task": {
    "question": "What is the total amount payable for this invoice in USD?",
    "quantity": 11,
    "unit_price_cents": 140,
    "adjustment_cents": 75
  },
  "harness_bundle": {
    "format": "rsi.git-harness-upload.v1",
    "reference": {"candidate_id": "42f407a4…", "git_commit": "b4882ddb…"}
  }
}
```

完整请求还含 `harness_bundle.manifest`、`files` 和 `baseline_delta`。同一次运行的终态归一化后如下。

```json
{
  "request_id": "3aff394d…",
  "state": "completed",
  "output": {"media_type": "text/plain", "content": {"kind": "inline", "value": "USD 14.65"}},
  "error": null,
  "receipt": {
    "candidate_id": "42f407a4…",
    "git_commit": "b4882ddb…",
    "session_id": "ses_d91c1622…",
    "binding": {"family": "opencode", "runtime_version": "1.18.32"},
    "activation_evidence": {"tree_digest": "e7a932f5…"}
  },
  "trace": {
    "format": "rsi.business-trace.v2",
    "attachments": [
      {"artifact_id": "opencode-events", "media_type": "application/x-ndjson", "size_bytes": 2078},
      {"artifact_id": "invoice-result", "media_type": "application/json", "size_bytes": 30}
    ]
  }
}
```

| 四类数据 | 这个案例怎么采 |
| --- | --- |
| **运行记录** | 外层服务记录 `request_id` 和各业务阶段。候选从 HTTP 请求解包到任务工作区。加载回执绑定原生会话、实际文件树和候选身份。 |
| **模型调用** | 实验服务的透传模型网关记录请求、响应和可用的耗时及用量，通过请求与原生会话关联。 |
| **执行事件** | 从 `opencode run --format json` 的原生事件提取 `invoice_lookup` 的工具调用 ID、输入、输出与状态。业务自己的前后处理由外层代码取证。 |
| **产物与变更** | `invoice-result` 附件记录最终金额。原生会话和日志可按终态清单下载，并校验附件长度及 SHA-256。 |

平台用请求 ID 找到同一轮的记录，再用原生会话 ID 对齐加载回执与模型调用。发票规则出现在模型实际收到的系统指令中时，可以形成 `harness.used` 事件。已有 API 可以保留自己的字段和响应形状，由平台连接器转换后供算法使用。

仓库内的发票 mock 用独立 Git 快照标识本次运行的 mock 代码，回报确定性模型版本。发票输入随任务提供，因此样例的 `data_version` 为 `null`。 [发票 mock 接收器](../../tests/e2e/invoice/receiver.py) · [版本联调脚本](../../tests/e2e/author_invoice.py)
