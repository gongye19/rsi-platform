# 独立业务 Agent 内网接入说明

这是一个独立业务服务参考实现。HarnessLens 通过 HTTP 接入，业务进程使用 Python 标准库和 OpenCode。默认发票数据、模型回答及模型用量是合成的。API 交互、OpenCode、工具调用、网关转发和证据归档都真实执行。

## 业务侧要实现的四件事

### 1. 实现任务、状态和取证接口

| 接口 | 必要行为 |
| --- | --- |
| `POST /solve` | 接收公开任务、`request_id`、Harness 版本、文件和摘要。持久保存接单记录，返回 `202` 和当前状态，交给后台执行。 |
| `GET /requests/{request_id}` | 返回 `queued`、`running`、`completed`、`failed` 或 `interrupted`。完成时提供 `session_id`。 |
| `GET /traces/{request_id}/{session_id}` | 验证两个 ID，读取已归档的 `answer`、`messages`、`api_calls`、`runtime_report`、用量和版本回执。 |
| `GET /health` | 报告业务服务及 OpenCode 版本。 |

接口代码见 [server.py](server.py)。相同 ID 和载荷重放返回原状态，已接单任务只执行一次。载荷冲突返回 `409`。先保存最终答案和完整 trace，最后发布 `completed`。示例使用单进程、有限并发和文件状态，进程中断后记录可查。真实业务可接自己的持久队列，以请求 ID 唯一约束实现同样的去重。取状态和结果只读。

### 2. 加按请求运行的 OpenCode 入口

将任务绑定到本次工作目录和固定的业务数据、工具权限与模型，校验后写入这轮候选文件，再走业务前处理 → `opencode run` → 业务后处理。样例开放 `project/AGENTS.md`，实际业务可按验证范围增加组件。运行结束后用同一环境 `opencode export <session_id>` 取得会话消息和工具轨迹。[run_mode.py](run_mode.py)

`runtime_report` 由业务收集器组合实际配置、工具回调、物化文件和模型请求中的工具定义。`tools/observer.mjs` 采集配置和工具回调，并向本机模型网关发送 `x-business-session-id`。候选指令是否到达模型，依据实际请求中的系统消息核验。

### 3. 在业务侧转发模型请求并采集 api_calls

```text
OpenCode → 私有回环模型网关 → 配置的上游模型
                ↓
    requests/<request_id>/provider.jsonl
```

[model_gateway.py](model_gateway.py) 为每个任务开启一个回环端口。OpenCode 拿到这个端口和本次临时凭据。上游 URL 与密钥配置在业务服务。网关把请求体送给固定的上游，转发 SSE 或普通 JSON 响应。每次调用完成或中断时，将实际请求、响应、用量、上游 HTTP 状态、时间、序号、`request_id`、`session_id` 和是否完整写入该任务的 `provider.jsonl`。网关保存诊断和已收到的流式事件，Authorization 请求头留在传输层。不完整的交换会让作业按执行失败处理。

如果已有模型网关，接入现有的实际请求、响应及用量记录即可，同时让它输出可归属于该请求和会话的同一批记录。当前参考网关实现 OpenAI-compatible `/v1/chat/completions`，其他模型协议由业务端按实际接口适配。

### 4. 保留业务端原件，按请求提供结果

| 业务请求目录中的文件 | 内容 |
| --- | --- |
| `request.json`、`status.json` | 接单载荷、摘要和终态，用于去重及轮询。 |
| `provider.jsonl` | 网关记录的原始模型交换，一次模型调用一行。 |
| `native-export.json`、`.runtime/business-events.jsonl` | OpenCode 原生会话导出和实际运行回调。 |
| `trace.json`、`result.json` | 可传输的答案与证据包、完成标记。 |
| `error.log`、OpenCode stdout/stderr | 失败定位材料，业务端保留。 |

样例把这些存在业务侧文件目录。真业务可以用数据库管理任务索引、状态和归档位置，用持久目录或对象存储保存大文件。业务端先落盘，HarnessLens 通过 trace 接口拉取并保存实验副本。业务端原件至少保留到覆盖拉取、重放和排障的窗口。当前 API 没有平台归档确认回调，按双方约定的保留期管理。台账、DuckDB、Excel、密钥和完整业务数据库留在业务侧。

## 在内网运行

1. 准备 Python 3.13（或以上），放入对应目标系统和 CPU 架构的 OpenCode 及其离线 npm 依赖，校对 [opencode.toml](opencode.toml) 中的版本、二进制、包路径和 SHA-256。`BUSINESS_OPENCODE_CONFIG` 可指向另一份配置，`OPENCODE_BINARY` 可覆盖二进制路径。现有运行记录使用 macOS 二进制，Linux 需带对应 Linux 发行版本。
2. 默认不需要上游凭据，启动后会转发给本机合成模型。要接内网模型，由业务服务配置 `BUSINESS_MODEL_BASE_URL`（例如内网模型网关的 `/v1`）、`BUSINESS_MODEL_NAME` 和上游需要的 `BUSINESS_MODEL_API_KEY`。可调整 `BUSINESS_MODEL_TIMEOUT_S`（单次模型连接或读取等待，示例 20 秒）和 `BUSINESS_OPENCODE_TIMEOUT_S`（整个 OpenCode 子进程，示例 30 秒）。同时按实际模型能力调整 `run_mode.py` 的上下文与输出 limits。
3. 通过部署配置设置 `DEMO_BUSINESS_TOKEN`，在此目录运行 `./start.sh`。示例监听 `127.0.0.1:8791`，跨机器时由业务端自己的 HTTPS 入口转发这四个路由。macOS 样例对子进程启用了回环网络限制。Linux 部署需用现有容器或网络策略约束 OpenCode 访问本机模型网关和经授权的业务依赖。真实工具、日志访问权限、运行隔离和留存策略由业务部署约定。
4. HarnessLens 配对应的业务、状态和 trace URL、认证、OpenCode 版本和适当的总超时。`cost_metric = "tokens"` 要求上游实际返回用量。用量缺失时业务端返回 `null`，可配置 `cost_metric = "wall_seconds"`。平台收到的整次 trace 上限是 32,000,000 字节，接入长上下文前用真实任务量测。

### 预先制作离线插件包

在能访问 npm 源的准备机上安装与目标 OpenCode 二进制同版本的 `@opencode-ai/plugin`，把 `node_modules` 作为压缩包根层目录打包。下面以 1.18.32 为例。

```sh
version=1.18.32
plugin_stage=$(mktemp -d)
npm install --prefix "$plugin_stage" --ignore-scripts --no-audit --no-fund "@opencode-ai/plugin@$version"
mkdir -p runtime/bin
tar -C "$plugin_stage" -czf "runtime/opencode-npm-$version.tar.gz" node_modules
shasum -a 256 "runtime/opencode-npm-$version.tar.gz"
```

把插件包和对应平台的 OpenCode 二进制带到内网。将目标配置的 `binary`、`npm_archive` 和 `npm_sha256` 填成实际值。配置文件内路径相对于该配置所在目录。运行时会校验版本和归档摘要。

迁移时带业务源码、工具、启动配置、测试和目标平台的运行依赖。凭据在目标机器注入，历史 `requests/`、`server.log`、`server.pid`、本机缓存和 `.local-token` 留在本机。默认样例可从上层用 `./start-business.sh` 初始化联调凭据，网关测试在本目录运行 `python3 -m unittest -q test_model_gateway`。
