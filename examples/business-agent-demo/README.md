# HarnessLens 与业务 Agent 的 HTTP 联调样例

这个目录模拟两个独立服务。业务端持有 OpenCode 运行环境和执行记录，自进化端持有题库、参考答案、候选和评分记录。联调数据为合成发票。

```mermaid
sequenceDiagram
    participant H as HarnessLens
    participant B as 模拟业务 API
    participant O as 独立 OpenCode 运行
    participant G as 业务模型网关
    participant M as 上游模型
    H->>B: POST /solve（公开任务、Harness、请求 ID）
    B-->>H: 202 和请求状态
    B->>O: 按请求启动 opencode run
    loop 等待完成
        H->>B: GET /requests/{request_id}
        B-->>H: 当前状态与阶段
    end
    O->>G: 实际模型请求
    G->>M: HTTP 转发
    M-->>G: 模型响应和用量
    G-->>O: 转发响应并保存 provider.jsonl
    O-->>B: 会话和模型输出
    B->>B: 导出会话，归档最终答案和 trace
    H->>B: GET /requests/{request_id}
    B-->>H: completed 与 session_id
    H->>B: GET /traces/{request_id}/{session_id}
    B-->>H: 业务答案、原生消息、实际请求与加载报告
    H->>H: 归档 → 评分 → TRAIN 提案与配对 → 冻结版本 → TEST
```

- `business/` 可以在本机单独启动。它在每个请求目录中实际启动 OpenCode 1.18.32，通过本机模型网关转发给上游模型，默认用本机确定性模型，把 OpenCode 返回的整数美分格式化成最终美元金额。用同一隔离环境导出 OpenCode 原生会话，并保存实际模型请求和组件加载回调。
- `platform/` 用 HarnessLens 的 HTTP 执行、快照物化、通道预检、评分和最终打包代码。演示脚本根据 TRAIN 实际输出，识别把应付额错算成毛额的试次，产生一个 `AGENTS.md` 候选。初筛和另一组 TRAIN 题的确认都要有改善、无回归，才冻结候选。TEST 参考答案留在 HarnessLens 端。
- API 只监听本机。两个进程各自读写自己的目录，单次任务、Harness、结果与证据通过 HTTP 交换。业务端的启动只需要本机 OpenCode 二进制、官方 npm 依赖和自己的 Python 代码。上层脚本只负责配置本机联调凭据。这里用本地确定性模型与规则提案验证接线，正式的 Discovery、Experience、Analyzer 和 Main 模型决策留给真实实验。

## 运行

先按[业务端安装说明](business/README.md#在内网运行)准备 OpenCode 和离线插件包。在 HarnessLens 仓库根目录安装项目依赖到 `.venv`。然后从本目录启动业务服务。

```sh
./start-business.sh
```

业务端可以拷到独立服务器并在 `business/` 直接运行 `./start.sh`。运行依赖和目录结构见[独立业务端说明](business/README.md)。默认业务 API 是 `http://127.0.0.1:8791`，日志在 `business/server.log`。

从此目录启动 HarnessLens 演示，用一个新的 run ID

```sh
./run-demo.sh invoice-e2e-gateway-local
```

结果在 `platform/runs/<run-id>/report.json`，逐阶段轨迹在同目录的 `batches/`。同一 run ID 可以复用已完成的批次。若批次因工程异常中断，保留原始证据供排查。业务端同一个 request ID 和同一请求内容会返回已完成结果。若同一个 ID 的输入变化，则返回 HTTP 409。

## 四个业务 API

| Endpoint | 内容 |
| --- | --- |
| `POST /solve` | 异步接单，返回 HTTP 202、请求 ID 和状态。 |
| `GET /requests/{request_id}` | 查询当前阶段和阶段时间戳，完成后可见 session ID。返回的状态包括 queued、running、completed、failed 和 interrupted。适合低频轮询。 |
| `GET /traces/{request_id}/{session_id}` | 一次取回最终业务答案、原生 OpenCode 消息、实际模型请求及响应、加载报告、用量和业务阶段。 |
| `GET /health` | 查询业务服务是否就绪。 |

除健康检查外，其余接口要求业务 Bearer 凭据。trace 和状态查询都是只读。重复提交相同载荷会返回原请求状态并复用已归档的结果。业务台账仅存在于本次请求的业务目录，OpenCode 实际调用固定、只读的 `invoice_lookup` 获取记录。

重新运行一次 API 联调并保存实测响应，使用新目录

```sh
python3 platform/probe_business_api.py platform/smoke/business-gateway-local
```

HarnessLens 通过 `platform/agent.toml` 的 `[status]` 启用异步轮询。独立探针也按相同顺序读取接口，并保存实际响应和传输字节。

## 换成真实业务服务器

业务团队保留现有前置处理和后置交付。在实验入口加入按请求物化 Harness 的执行方式，接单后返回请求 ID，完成后通过状态返回会话 ID。业务服务按请求和会话打包最终答案、OpenCode 原生消息、实际模型调用和加载证据，供 HarnessLens 一次读取。当前示例的可编辑面是项目 `AGENTS.md`，真实可编辑组件由业务端能力和部署安全策略决定。HarnessLens 端更新 `platform/agent.toml` 的业务 URL、status URL、trace URL 和字段映射即可用同一接入协议。跨机器需要真实服务的 HTTPS 地址，并在两台服务器分别配置同一鉴权凭据。平台只需要 HTTP 可达。上线前按[独立业务端接入清单](business/README.md)准备真实业务工具、模型网关及证据存储。

演示脚本默认使用当前 HarnessLens 仓库。单独拷贝示例目录后，可通过 `HARNESSLENS_ROOT` 指向平台安装目录。跨机联调时用 `DEMO_AGENT_CONFIG` 指向填好三个远端 URL 的 TOML 文件，并从部署环境注入 `DEMO_BUSINESS_TOKEN`。只测四个 HTTP 接口时，给 `platform/probe_business_api.py` 设置 `DEMO_BUSINESS_URL` 和同一个业务凭据。
