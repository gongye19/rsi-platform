# Python／HTTP 业务 agent 接入

业务代码内部调用 OpenCode serve 时，新增辅助客户端、请求日志、草稿模板和待填项见 [serve接入预备指南](BUSINESS-SERVE.zh-CN.md)。这不代表真实业务服务已经联调，也不改变内置FDA原生入口的限制。

HarnessLens 现在可以通过配置调用现有 Python 函数或同步／异步 HTTP JSON 接口，业务源码无需引入 HarnessLens。
调用适配位于 `harnesslens/harnesses/business_agent.py`，通用执行生命周期位于 `harnesslens/evaluation/business_runtime.py`。
CRM 和配置驱动的 JSONL benchmark 共用训练、候选预检、评分、独立测试和恢复路径。
新增问答题库可按 [通用 benchmark 接入](BENCHMARK-ADAPTERS.zh-CN.md) 配置；特殊交互环境需实现 benchmark 适配器。

`--harness opencode` 仍指定优化器用于分析、编辑等工作的运行时；实际解题的业务 agent 由 `--agent-config` 独立指定。
不传这个参数时，继续使用原来的 OpenCode 求解器。

## 双服务器 HTTP 对接契约

独立业务端和自进化端采用异步提交、轮询状态、一次读取最终结果的四个路由。模拟业务已覆盖全部路由。真实业务可复用现有路由名称，HarnessLens 通过 TOML 映射字段。跨服务器使用 HTTPS；执行、状态和轨迹请求均带业务服务认证。下面的 `GET` 请求只通过路径传参，无 JSON body。平台侧字段映射见 [HTTP 配置模板](../examples/agents/http-trace.toml)。

| 路由 | 请求发起方 | 成功返回 |
| --- | --- | --- |
| `POST /solve` | HarnessLens，实验必需 | HTTP 202，返回已接单的请求 ID 和状态。 |
| `GET /traces/{request_id}/{session_id}` | HarnessLens，实验必需 | HTTP 200，一次返回已持久化的最终业务答案和本次执行证据。 |
| `GET /requests/{request_id}` | HarnessLens 异步轮询及运维 | HTTP 200，当前业务阶段和时间戳；完成时返回会话 ID。 |
| `GET /health` | 部署和运维探针 | HTTP 200，服务就绪及运行版本。检查本机依赖即可，避免发模型请求。 |

### 业务 OpenCode 版本

在自进化端的业务接入 TOML 中，在已有的 `[agent]` 段里配置本轮实际业务版本。例如

```toml
[agent]
opencode_version = "1.18.31"
```

支持指定 **1.18.31 起的稳定发行版本**，旧配置省略时仍使用 1.18.32。平台将配置值纳入实验指纹，收到回执时要求与实际业务版本完全相同。不同实验可以使用不同业务版本；更换版本用新的 run ID。平台执行分析和编辑的本地 OpenCode 由 `HAI_OPENCODE_BIN` 和 `HAI_OPENCODE_VERSION` 单独配置。

新版本若延续相同 HTTP 协议和组件证据，可更新业务部署、跑一题验证，再改平台这一个字段。实际验收仍要检查二进制版本、OpenCode 会话导出、候选指令进入实际模型系统消息、工具调用和正常评分。独立业务样例已在 **1.18.31 和 1.18.32** 上做了完整验证，范围是该样例声明的 `instructions_rules`。业务方如果开放更多组件，应逐个验收。

### 四个接口的字段

#### 1. `POST /solve`

| 请求字段 | 必填 | 类型与含义 |
| --- | --- | --- |
| `request_id` | 是 | 字符串，HarnessLens 生成的幂等标识。目前为 64 位小写十六进制；业务端按原值保存与返回。 |
| `task` | 是 | 对象，仅含公开任务。首批用 `question` 表示题面；其余字段按业务任务 schema 约定，可放经授权的数据引用。 |
| `harness_version` | 是 | 字符串，如 `v0` 或 `candidate-01`。 |
| `harness_files` | 是 | 对象，包含 `home` 与 `project` 两张表，各自将相对路径映射到文件正文。空范围传 `{}`。 |
| `harness_digest` | 是 | 字符串，`harness_files` 规范 JSON 的 SHA-256 摘要。 |
| `component_policy` | 否 | 对象，本次实验的组件允许和禁止范围。业务端同时执行自己配置的允许列表。 |
| `tool_patches` | 否 | 对象，工具说明或参数描述补丁。只有确认业务端能加载该组件时发送。 |
| `task_id`、`scope`、`seed` | 否 | 分别为字符串、`TRAIN`/`TEST`、整数。用于排查、隔离和配对。模型支持固定种子时才应用 `seed`。 |

业务端持久化接单后返回 HTTP 202，例如 `{"request_id":"原请求ID","state":"queued"}`。工作进程随后执行 OpenCode。相同输入重放时沿用原请求，等待中返回 202，已完成或失败等终态返回 HTTP 200 和原状态。答案与 trace 由 GET 统一读取。

#### 2. `GET /traces/{request_id}/{session_id}`

状态为 `completed` 后，下面字段应在一次 GET 中可读。两个路径 ID 都要匹配实际执行。

| 返回字段 | 类型与含义 |
| --- | --- |
| 顶层身份回执 | 六个字符串均必填。分别为 `request_id`、`session_id`、`harness_version`、`harness_digest`、`opencode_version`（实际业务版本，与 `agent.opencode_version` 相同）和 `component_protocol`（`harnesslens.opencode-components.v1`）。 |
| `answer` | 异步协议必填，经过业务后处理的非空最终文本。平台按 `agent.answer_path` 读取此字段并评分。 |
| `messages` | 必填，OpenCode 原生消息数组，每项含 `info` 与 `parts`。保留工具调用 ID、输入、结果和执行状态。 |
| `api_calls` | 必填，实际执行模型调用数组。每项含真实 `request` 对象和 `response`，建议附 `upstream_status`、`usage`、时间或请求 ID。用于核对 Harness 是否进入实际模型请求。 |
| `runtime_report` | 必填，实际加载报告对象。包含 `schema = harnesslens.channel-load-report.v1`、`harness = opencode`，以及实际加载配置、原生回调等组件证据。 |
| `usage` | 必填，对象。必须有 `total_tokens`；没有提供方计量时用 `null`，平台配置按耗时计量。可带 `input_tokens`、`output_tokens` 和 `cached_input_tokens`，缓存量作为单列披露。 |
| `business_stages`、`revision`、`data_revision` | 可选，分别为阶段记录数组、实际业务部署版本、业务数据快照版本。 |

平台通过 HTTP 获取后归档原件和实际模型请求，然后评分和分析。首版按单试次一次返回完整 JSON；响应超过 **32,000,000 字节**需要另做压缩读取或分段协议，当前适配器尚未接入。

#### 3. `GET /requests/{request_id}`

| 返回字段 | 类型与含义 |
| --- | --- |
| `request_id`、`state` | 必填字符串。`state` 取 `queued`、`running`、`completed`、`failed` 或 `interrupted`。 |
| `stage`、`updated_at` | 当前或最近阶段与 RFC 3339 时间字符串。固定一组阶段，如 `build_business_context`、`prepare_harness`、`opencode_run`、`export_session`、`render_business_answer`、`archive_trace` 和 `result_ready`。失败时可记录为 `execution_error`。 |
| `stages` | 阶段历史数组，每项为 `{"stage":"opencode_run","at":"2026-12-04T04:00:00Z"}`。 |
| `session_id`、`error` | 状态为 `completed` 时必须返回 `session_id`。失败或中断可返回下文的结构化 `error`。 |

已知请求执行失败时，状态查询本身仍返回 HTTP 200，正文中为 `state = failed`。完全不存在的请求返回 404。只有最终答案和完整 trace 都已持久化且可读时才标记 `completed`。

#### 4. `GET /health`

返回 `status: "ready"` 和 `opencode_version: string`，可带 `revision` 或模型别名 `model`。未就绪时返回 HTTP 503；健康检查只报告状态和版本。

#### 统一错误格式和重放规则

错误响应使用 `{"error":{"code":"REQUEST_ID_CONFLICT","message":"请求 ID 已被另一份载荷使用"},"request_id":"..."}`。已知请求 ID 时附带顶层 `request_id`。状态接口可复用这一 `error` 对象。业务端保留完整诊断，API 返回可对接的错误描述。

| HTTP | 典型情况 | 处理 |
| --- | --- | --- |
| 400／422 | 字段、文件摘要或组件能力不符合契约 | 修正输入后再调用。 |
| 401／403 | 鉴权未通过 | 检查服务凭据和权限。 |
| 404 | 请求或轨迹不存在，或会话 ID 不匹配 | 核对两端记录的请求和会话。 |
| 409 | 同 ID 绑定了其他载荷或执行版本 | 查原请求和实际版本。相同载荷按原状态返回，避免重复创建会话。 |
| 429／503 | 限流、业务 worker 忙或未就绪 | 在确认业务端没有接单后决定是否重试。 |
| 5xx／超时 | 执行或依赖故障，或客户端等待已结束 | 作为工程异常保留证据。先查询原 `request_id`，确认远端状态后再处理。 |

### 业务端怎样实现

推荐业务端独立实现 HTTP 处理、`opencode run` 和取证。两边只共享上述 JSON 契约。当前独立样例在业务进程中使用 Python 标准库和本机 OpenCode，自行校验 Harness 文件、准备本次运行目录、导出会话并保存实际模型请求。协议里的 `harnesslens.*` 是回执标识。现有共享接收函数也可供同进程 Python 接入复用。

**执行请求。** HarnessLens 传 `task`（公开题面与业务输入）、`request_id`、`harness_version`、`harness_files`（`home`/`project` 下的相对文件名和正文）和 `harness_digest`。可按能力传 `component_policy`、`tool_patches` 和 `seed`。首批可用 `AGENTS.md` 验收。服务端用固定组件允许列表校验文件和补丁，使用同一算法核对文件摘要，再在本次请求的独立环境加载。两台机器之间传文件内容，不传本机路径。让业务代码从 `task` 拼接上下文，避免把已拼入候选指令的 `{prompt}` 当作任务发送，否则模型在用户消息里看到指令也会混淆加载核验。

`harness_digest` 在现有适配器中是 `harness_files` 规范 JSON 的 SHA-256。Python 写法为 `sha256(json.dumps(files, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")).hexdigest()`。接收端的固定 Harness 配置、工具权限、数据环境及模型选择由业务服务配置，客户端可编辑范围以双方允许的交集为准。对当前共享 sidecar，先支持按请求运行的 `opencode run`。如果保留 serve，需证明两个并发请求各自使用正确版本及环境，单设 session ID 无法做到环境隔离。

**执行返回。** 业务进程先保存请求和状态，再异步执行。完成后将实际用户收到的文本与 trace 一起归档。若 Excel、图表或报告文件本身参与评分，需要接入单独的下载和评分约定。

**幂等与超时。** 在业务侧按 `request_id` 保存请求载荷摘要、状态、会话、最终结果及 trace。HarnessLens 发一次 POST，读取轻量状态直到完成，然后发一次 trace GET。`agent.timeout` 作为提交、轮询、取结果的共享时限。若轮询超时或任务失败，保留已收到的回执与最后一次业务状态，按工程异常处理。用原 `request_id` 查服务端状态，避免重复提交或误判已取消。待处理状态的响应上限为 65,536 字节，完整结果的响应上限为 32,000,000 字节。

### runtime_report 的来源

`runtime_report` 在业务端生成。独立样例的 OpenCode 插件用 `config` 回调记录实际生效的配置，用 `tool.execute.after` 回调记录工具事件及会话 ID。业务占位配置和本轮候选文件在目录中可读，但文件到达只能证明物化。运行结束后，业务收集器把以下信息组合起来：

| 字段 | 来源 |
| --- | --- |
| `candidate_files` | 本次请求的工作目录中实际物化的组件文件。 |
| `effective_config` | OpenCode `config` 回调看到的最终配置，发布前去掉凭据。 |
| `native_component_events` | OpenCode 配置、工具及其他所需的原生回调；工具事件记录会话和调用 ID。 |
| `tool_definitions` | 本次实际模型请求中携带的工具定义。 |
| `native_evidence` | 本次回调记录的摘要等索引。 |

HarnessLens 用 `runtime_report` 与 `api_calls` 一起做候选加载预检。例如，`AGENTS.md` 的规则还必须出现在实际模型请求的系统消息里。`opencode export` 只用于导出原生会话消息，业务侧另外采集上述回调和实际模型请求。

### 数据归属与传输

| 数据 | 产生或维护位置 | 传输与保留 |
| --- | --- | --- |
| 题库、TRAIN/TEST 划分、参考答案、评分规则 | 自进化端冻结和管理。题目若由业务提供，在实验准备时导入经授权的评测样本 | 每次只发该题的公开任务字段和必要输入引用。参考答案和评分规则留在自进化端；TEST 结果不进入优化器。 |
| 基线/候选 Harness、组件版本、父子关系、配对和预算 | 自进化端 | 只下发当前所需 Harness 文件、身份和可编辑策略。两端都保留本次请求与版本的关联；训练选版历史留在自进化端。 |
| 台账、DuckDB 数据与知识库、原始 Excel、业务工具、服务密钥、运行容器及 OpenCode 全量本地会话库 | 业务端 | 日常联调无须跨服务器复制这些资源。以固定业务数据快照和权限执行。必要的取数/工具结果作为本次 trace 的经授权证据传回。 |
| 最终业务答案 | 业务端后处理 | 异步模式与 trace 随同一个 GET 返回，平台按送评原文写入 `answer.txt` 和 `trial.jsonl`，业务端保留按请求查询的副本。 |
| 本次会话与工具轨迹、实际模型请求响应、版本加载回执、执行 token | 业务端执行 | 通过 GET 拉取经授权的本次记录，平台保留 `collected_trace.json`、`api_calls.jsonl` 和传输回执 `agent_transport.jsonl`。无需复制整套日志库。 |
| 评分、通过率、配对比较、Experience、Analyzer、预检结论、最终选版、分析与 Judge 用量 | 自进化端 | 本机落盘并供实验界面使用。执行用量来自业务 trace，分析和 Judge 用量来自平台侧各自的模型调用。 |

实验期间，业务端原始记录至少要保留到平台成功收录且本轮故障恢复窗口结束。跨机器交付前在业务端过滤凭据及不允许出域的内容，保留可验证的组件文本、消息身份、工具调用参数及允许披露的结果。平台评级只读归档。若评分必须使用业务源数据，应另行准备允许的评测快照或约定评测访问方式，不能从生产账号临时补口径。

### HarnessLens 的文件归档和 SQLite

HarnessLens 先按 `request_id` 和 `session_id` 核对远端回执，将允许传输的最终答案、消息、实际模型调用和加载报告落盘，再评分和供分析读取。两台服务器各保存一份。业务侧从实际模型网关采集调用，保存该任务的原件供重取和排障。HarnessLens 从 HTTP 拉取并在实验目录保存副本，后续评分和分析读取本地归档。

| 存储 | 默认位置 | 内容 |
| --- | --- | --- |
| SQLite | `runs/service/state.sqlite` | 任务状态、配置标识和指纹、执行尝试及服务事件，供调度与界面读取。使用 `--state-dir` 时，数据库随服务状态目录一起移动。 |
| 单试次文件 | `runs/train/<run_id>/rollout_artifacts/benchmark_groups/<group>/trials/<task_digest>/trial_<n>/` | `workspace/collected_trace.json` 是接收并脱敏后的完整证据。`api_calls.jsonl` 保存逐次模型调用。`agent_transport.jsonl` 保存提交、状态与取证回执，内含一份脱敏后的 trace。`trial.jsonl` 关联这些证据的路径和摘要，并记录本次评分和用量。送评正文另存 `answer.txt`，评分诊断另存 `grading.json`。 |
| TRAIN 实验文件 | `runs/train/<run_id>/` | `controller_state.json`、`creation_budget.json`、候选和比较证据、`submission/final.json`。用于续跑、追溯选版及复查。 |
| TEST 评测文件 | `runs/test_baselines/<test_id>/`、`runs/test_candidates/<test_id>/` | 保存初始版和冻结版的评测结果及试次。TEST 内容与反馈留在评测路径。 |

部署时为 `runs/` 使用持久盘并按访问权限管理。迁移或备份时同时保留任务数据库和实验文件目录，避免界面任务仍在但证据路径缺失。按业务版本、平台 run ID、业务 request ID 和 session ID 查找对应记录。传输回执和独立调用文件保留了部分相同内容，估算存储量时按实际落盘文件统计。

现有四个接口没有单独的归档确认回调，业务端按双方约定的留存窗口清理。遇到本端超时或归档中断，先根据保留的请求 ID 查询业务侧，可以重取已完成的 trace。当前适配器遇到已保留的异常或中断试次会停住，值班人员先核对原请求和已产生产物。恢复流程不会盲目重发任务。

### 联调验收

1. 同一道公开 TRAIN 题分别执行 `v0` 和一个改过 `AGENTS.md` 的候选。检查业务模型请求中确实出现对应版本的系统指令，平台收到的是实际业务答案。
2. 两个版本并发执行，校验会话、请求 ID、Harness 摘要和模型请求逐条匹配。通过 GET 能回读每次证据，不能用错的 session 读取。
3. 在任务运行中或完成后重放 POST，确认复用同一请求且没有新的模型调用。模拟状态超时和会话错配，确认保留诊断并按工程异常处理。
4. 确认平台能从本次归档独立评分、按角色记录用量，并确认业务请求和业务日志中没有参考答案或 TEST 评分反馈。
5. 抽查业务网关的调用原件、trace 中的 `api_calls` 和平台的 `api_calls.jsonl` 是否逐条一致，包括请求与会话身份、SSE 结束状态、HTTP 状态和用量。用真实样本量测传输大小及磁盘占用，联调失败时验证已采集的诊断可回读。

## Python 函数

复制并修改 [示例配置](../examples/agents/python.toml)。例如已有函数为
`business_agent.api.solve(question, config_dir)`，返回 `result.text`、`metrics.total_tokens` 和 `messages`：

```toml
[agent]
type = "python"
name = "my-business-agent"
function = "business_agent.api:solve"
python = "/path/to/business-project/.venv/bin/python"
python_paths = ["/path/to/business-project"]
timeout = 600
answer_path = "result.text"
usage_path = "metrics.total_tokens"
trace_path = "messages"
# pass_env = ["BUSINESS_MODEL_KEY"]

[agent.arguments]
question = "{prompt}"
config_dir = "{harness_dir}"

[capabilities]
channels = ["instructions_rules"]
```

只映射原函数已有的关键字参数。同步函数、异步函数、JSON 对象、dataclass 和支持 `model_dump` 的返回值均可使用。
调用在指定解释器的独立进程中执行，支持自己的虚拟环境和包路径。相对路径以 TOML 所在目录为基准。
超时会终止本次调用的进程组；stdout、stderr 和响应保留在本次执行目录。

默认 `sandbox="auto"`：macOS 使用 Seatbelt，Linux 需要 bubblewrap。
业务源码及声明的资源只读，本次任务目录可写；source/harness 在子进程中受写保护，宿主评分文件不交付。
若业务函数需要额外本地资源，用 `read_roots` 声明；显式 `sandbox="none"` 会关闭文件隔离。
凭据通过 `pass_env` 指定变量名，父进程的其他模型密钥不会自动传入。

## HTTP API

复制并修改 [示例配置](../examples/agents/http.toml)：

```toml
[agent]
type = "http"
name = "my-business-service"
revision = "v1"
url = "https://your-business-service.example/solve"
token_env = "BUSINESS_AGENT_TOKEN"
timeout = 600
answer_path = "data.answer"
usage_path = "data.usage.total_tokens"
trace_path = "data.messages"

[agent.body]
question = "{prompt}"
# 若已有服务支持幂等字段，可映射：
# request_id = "{request_id}"

[agent.body.options]
instructions = "{harness_files}"
```

`token_env` 发送 Bearer 认证；自定义敏感头可配置 `[agent.headers_env]`，例如 `X-API-Key="BUSINESS_API_KEY"`。
固定非敏感头使用 `[agent.headers]`。认证头不写入请求记录，不跟随重定向，不自动重试。
本机服务可用 HTTP，远程服务使用 HTTPS。上面的配置是同步模式。使用带 `[status]` 的 [异步模板](../examples/agents/http-trace.toml) 时，平台从状态接口等到完成，再从 trace 获取最终答案。

HTTP 超时只代表客户端停止等待，不能保证远端任务已取消。已有的 `request_id` 幂等能力可以避免手动恢复时重复执行。
本地成功结果会缓存；失败响应及状态保留，不能用零分代替接口故障。
`revision` 用于区分远端部署版本；框架无法独立证明远端代码、数据或配置没有变化。

## 参数映射和交付内容

| 占位符 | 内容 |
| --- | --- |
| `{prompt}` | 候选常驻指令 + 公开任务与工具使用说明 |
| `{instructions}` | 候选常驻指令 |
| `{harness_dir}` | 本次候选 project 目录，仅本机或共享文件系统可访问 |
| `{harness_files}` | `{"home": {"路径": "正文"}, "project": {"路径": "正文"}}`，用于传完整候选文件 |
| `{harness_digest}` | 已交付文件的内容指纹 |
| `{workspace}` | 本次任务的独立目录，公开 source 在其下 |
| `{task}` / `{task_id}` | 公开任务对象／任务 ID，不含参考答案及 grader |
| `{request_id}` / `{trial_id}` | 固定调用身份／trial 标识 |
| `{seed}` | 新旧候选配对使用的相同 seed，只有接口本来支持时才映射 |
| `{scope}` | TRAIN 或 TEST |
| `{model}` / `{steps}` / `{timeout}` | 运行配置中的名称及限额 |

整个值等于占位符时保留对象、列表、数字类型；字符串内嵌占位符时转为文本。
返回字段支持 `data.answer` 这样的路径，以及 `items.0.text` 这样的列表索引。`answer_path=""` 表示整个返回值就是答案。

远程服务应接收 `{harness_files}`，不能直接读取客户端的 `{harness_dir}`。
CRM 的数据库工具需要在业务 agent 的环境中可用；远程机器不能直接使用本机 localhost 的数据库代理。

## 轨迹、用量和加载证据

默认 `trace_path="messages"` 接收常见 conversation 消息：`role` 为 user/assistant/tool/system/developer。
已有 OpenCode 原生消息 `[{"info":...,"parts":...}]` 可设置 `trace_format="opencode"`，适配层会转换真实的文本、工具调用和结果。

默认 `cost_metric="tokens"`，要求 `usage_path` 返回有效 token 数；缺失时停止，不补零。
若原接口不返回用量，可显式选择 `cost_metric="wall_seconds"`，保留 `total_tokens=null`，另外记录实际耗时。
HarnessLens 的总预算仍以 interaction/session 计量，耗时没有被冒充为 token。

只返回字符串的已有函数也能做执行验证：

```toml
[agent]
type = "python"
function = "business.api:solve"
answer_path = ""
cost_metric = "wall_seconds"
require_trace = false
[agent.arguments]
question = "{prompt}"
```

但行为感知演化需要内部行为证据。要通过候选 channel preflight，可配置 `api_calls_path` 指向业务 agent **已有的真实模型请求／响应记录**，或使用下述独立 trace 接口。
其格式为列表，每条至少含 `request` 和 `response`；也可含 `upstream_status`、`usage`。
这与适配器保存的 Python／HTTP 传输回执是两类记录：发送成功不等于系统提示词、skill 或工具配置已经加载。
缺少模型请求证据时，可执行和评分，但候选预检不会据此通过，也不会被晋升。

`[capabilities].channels` 声明业务接口实际可交付的能力。默认仅 `instructions_rules`；支持共享接收端或等价加载器时可用 `channels = ["*"]` 声明16类，也可填任意子集。
这与实验 profile 的 `[components]` 是两件事：服务声明能力上限，实验配置允许范围，两者取交集，模型再自主发现和选择；换 benchmark 名称不会改变这两个边界。
原服务没有加载机制时，声明不会自动给它添加功能，不能仅凭一个答案证明全部支持。

组件目录为 [16类编辑组件＋5类仅提案](OPENCODE-COMPONENTS.zh-CN.md)。Python/HTTP交付层现已接受全部16类，不再截断到四类。
声明原生能力时，必须交付 `{harness_files}` 或 `{harness_dir}`，并启用 `require_harness_receipt=true` 或独立 `[trace]`。
工具说明/参数指导还需将 `{tool_patches}` 映射到业务函数参数或HTTP body，不能只发送文件却丢掉工具patch。
需要服务端真实 `runtime_report`（`harnesslens.channel-load-report.v1`）和实际模型请求；本机准备好的文件不充当远端运行报告。
旧别名 `project_instructions` 规范化到 `instructions_rules`。

### 可选的共享接收函数

以下共享原生辅助代码的依赖包以 OpenCode 1.18.32 为基准。上面的跨版本能力适用于使用独立业务执行器的 HTTP/Python 协议。

平台提供 `harnesslens.harnesses.opencode_execution.prepare_received_harness` 和 `refresh_report`。
将整个仓库放入内网Python路径后，可以在现有业务函数/HTTP处理函数中调用；不要求更换现有服务框架。
以下为嵌入现有调用链的核心部分，不是把另一个Agent服务替换掉：

```python
from harnesslens.harnesses.opencode_execution import prepare_received_harness, refresh_report

prepared = prepare_received_harness(
    workspace=isolated_request_directory,
    harness_files=request["harness_files"],
    tool_patches=request.get("tool_patches", {}),
    component_policy=request.get("component_policy"),
    fixed_config=business_model_provider_config,
    max_steps=40,
)
# 用 prepared["environment"] 覆盖本次子进程环境；不用 --pure。
# 清除旧的 OPENCODE_DISABLE_AUTOCOMPACT / OPENCODE_DISABLE_PRUNE 等强制禁用项。
# 原有业务调用启动同一个 OpenCode 1.18.32，使用：
# [opencode_bin, *prepared["command_arguments"], question]
# 数据/业务工具、进程隔离、模型请求代理/trace仍使用业务自己的设施。
errors = refresh_report(prepared["report"], isolated_request_directory, actual_api_calls_jsonl)
if errors:
    raise RuntimeError("; ".join(errors))
# 返回 prepared["report"] 为 runtime_report，并按下节协议返回真实会话回执。
```

每个请求使用独立目录和环境；不会写业务全局 AGENTS.md、Skills、配置目录或覆盖线上版本。
`business_model_provider_config` 来自服务自己的固定设置；不要让优化器覆盖模型、Provider、采样或总预算。
引用资料、额外运行依赖和远端MCP网络可达性由该隔离业务环境预先提供。
接收端会加载本地插件/工具、Command、参考目录及原生配置；包内提供锁定的JS依赖，不在试验期间自动安装候选指定包。
回执匹配 request_id、harness_digest、harness_version、OpenCode版本、组件协议和真实session_id；它仍不能代替运行时/请求生效检查。

## 独立 trace 接口

示例见 [http-trace.toml](../examples/agents/http-trace.toml)。配置 `[status]` 表示异步 HTTP 模式，`agent.answer_path` 从最后的 trace 响应读取。省略 `[status]` 时，兼容同步 HTTP／Python 模式，从提交响应读取 `answer`，再用独立 GET 获取证据。

`status.url` 使用 `{request_id}` 路径参数，默认每 2 秒轮询，并沿用提交端的鉴权环境变量。可用 `status.poll_interval`、`status.token_env` 或 `status.headers_env` 单独配置。
`trace.url` 可包含 `{request_id}`、`{harness_version}` 和 `{session_id}`。异步模式要求 `trace.session_id_path`，从完成状态中读取会话 ID；同步模式从执行响应读取。占位符只允许在 URL 路径中，值会编码。
认证使用 `trace.token_env` 或 `trace.headers_env`；不跟随重定向，不自动重试。

这个 URL 指向你已有的 trace 服务，需要聚合 OpenCode 会话和 provider 调用记录。
它不是 OpenCode 原生 `/session/.../message` 的别名，也不会从答案中补造轨迹。
只读 OpenCode 会话消息还不足以验证实际模型请求；聚合接口应返回：

```json
{
  "request_id": "本次请求ID",
  "session_id": "ses_...",
  "answer": "经过业务后处理的最终答案",
  "harness_version": "本次版本",
  "harness_digest": "本次交付文件摘要",
  "opencode_version": "1.18.32",
  "component_protocol": "harnesslens.opencode-components.v1",
  "messages": [{"info": {"role": "assistant"}, "parts": []}],
  "api_calls": [{"request": {}, "response": {}, "upstream_status": 200}],
  "usage": {"total_tokens": 123},
  "runtime_report": {"schema": "harnesslens.channel-load-report.v1", "harness": "opencode"}
}
```

上例中的空消息/请求/报告仅展示结构，实际必须返回完整记录和加载内容。
六个身份字段不匹配或缺失会拒绝结果；单独的 trace 原件保存在 `collected_trace.json`，并绑定到传输回执。
还应在业务参数映射中发送 `{request_id}`、`{harness_version}`、`{harness_digest}`，让服务关联本次执行。
`{component_protocol}` 是包含完整目录的 JSON 对象，服务回执中填写其 `schema` 字符串。
仅发送成功或仅有回执仍不能通过通道生效验证。

## 检查与运行

仅检查配置格式，不调用业务服务：

```bash
.venv/bin/python scripts/check_business_agent.py --config examples/agents/python.toml
```

显式调用一次已有业务 agent（会使用它的真实资源）：

```bash
.venv/bin/python scripts/check_business_agent.py --config /path/to/agent.toml \
  --prompt "你的公开测试问题" --harness-dir /path/to/harness --output ./runs/agent-check-new
```

接入同一套 CRM 10/3 拆分：

```bash
.venv/bin/python scripts/check_env.py --cell crm --harness opencode --agent-config /path/to/agent.toml
scripts/run_e2e.sh --run-id crm-business-001 --cell crm --harness opencode --agent-config /path/to/agent.toml

.venv/bin/python run_test_baseline.py --run-id crm-business-test --benchmark dab-crmarenapro \
  --agent-config /path/to/agent.toml
.venv/bin/python run_test_candidate.py --run-id crm-business-test --benchmark dab-crmarenapro \
  --agent-config /path/to/agent.toml --patch-json runs/train/crm-business-001/submission/final.json
```

也可使用环境变量 `HAI_AGENT_CONFIG`。恢复同一次实验必须使用相同配置、源码、数据和拆分；改变设置应新建 run-id。
原 OpenCode 求解模式仍是默认值。这次代码验证使用了本地 Python／HTTP 服务与模拟模型，没有运行正式优化实验或调用未提供的业务地址。
