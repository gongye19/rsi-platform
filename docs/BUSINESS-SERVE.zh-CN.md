# 业务代码 → OpenCode serve：预备接入与待补配置

目标调用链：平台 → 现有业务 Python/HTTP 入口 → 业务隔离环境内的 OpenCode serve → 模型。
平台交付公开题目与候选组件，业务返回答案、真实会话、模型请求/响应、用量和加载回执。
这些预备能力不表示已接通真实业务服务，也不会自动替换当前 FDA 原生 CLI 求解器。

## 已实现和已验证的范围

- 既有 `business_agent.py` 支持同步 HTTP 和 Python 函数、字段映射、独立 trace GET、身份回执核验、原生消息转换及原件保留。
- 新增 `harnesslens.harnesses.business_serve.OpenCodeServeClient`，支持固定 **1.18.32** 的健康检查、创建 session、发送 message/command、读取 session/messages、abort。每次请求携带目录作用域；支持服务认证，拒绝重定向，不自动重试付费请求。
- `BusinessRunJournal` 提供跨进程独占锁、请求/候选/载荷身份、原子状态记录、成功结果缓存及摘要校验。远端状态不确定时阻止再次提交，支持核对已有 session 后收集结果，支持记录取消请求。
- `collect_result` 在业务主机上汇集真实 session 消息、专属 provider trace 和实际加载报告；从 provider 已报告 usage 求和，不用会话文本伪造模型请求，不把缺失 usage 当0。继续使用既有 `refresh_report` 和平台 channel preflight 校验生效。
- 草稿业务配置会在发请求前拒绝。离线清单工具只列缺项，完全不访问业务或模型。
- 单元/模拟 HTTP 测试覆盖成功缓存、身份改变、请求不确定、恢复关联、错误 session、取消、版本不匹配和缺证据。固定版本 serve 的原生端点与本机二进制 OpenAPI 对齐。

这不是新的业务 Web 框架。业务自己的路由、鉴权、数据库工具、沙箱 provisioner、异步工作队列仍由业务实现；平台适配器不会用“HTTP发送成功”代替组件实际加载。

## 待填写项（现在均为空，不猜测业务接口）

先复制两个模板为不提交的 `*.local.toml`：

- `examples/agents/company-serve-draft.toml`：**平台调用业务入口**的配置。
- `examples/business/serve-deployment.toml`：**业务侧 serve/隔离/工具/恢复设施**清单，不是 `--agent-config`。

| 配置 | 应填写内容 | 验收方法 |
| --- | --- | --- |
| agent.url/function、revision | 真实业务同步接口/函数和部署版本 | 一题独立测试，返回最终答案 |
| token_env / serve.password_env | 实际鉴权环境变量名，秘密留在各自服务器 | 不带认证拒绝；秘密不进入回执/仓库 |
| answer/usage/trace/api_calls/runtime_report/receipt路径 | 从真实业务响应提取的字段路径 | 六类回执身份匹配，模型请求有真实内容 |
| capabilities.channels | 实测能加载的组件子集 | 候选文件加载、实际请求及调用证据通过 |
| serve.url/directory/provider/model | 业务隔离实例和固定模型 | health版本正确，每请求目录与session独立 |
| isolation.provisioner、acceptance_record | 创建隔离环境的真实函数/设施及验收记录 | 私有文件、宿主评分材料、无关网络不可达 |
| tool_environment.* | 业务工具、数据版本、同一划分数据指纹和实测记录 | SQL/文档工具成功且不能读取参考答案 |
| recovery.lookup_by_request/cancel_request | 业务自己的持久请求查询与取消入口 | 超时后能查到原请求，确认停止后才恢复 |
| tool_environment.remote_fda_adapter | FDA业务/工具环境适配器的实际入口 | 全链路冒烟通过；不得直接删除原生入口守卫 |

离线检查（缺项返回退出码2是预期行为）：

```bash
.venv/bin/python scripts/check_business_integration.py \
  --adapter examples/agents/company-serve-draft.toml \
  --deployment examples/business/serve-deployment.toml
```

填满字符串仍然不等于验收通过。完成隔离、工具、trace、取消和恢复实测后，才将私有适配配置的 `agent.readiness` 改为 `ready`，并使用原来的 `scripts/check_business_agent.py` 做显式业务冒烟。该冒烟会消耗真实业务/模型资源。

## 业务接收端接入步骤

1. 校验平台 request_id、候选版本、文件摘要和组件许可。使用 `prepare_received_harness` 在**本次请求独立目录**物化文件和运行时插件，保留其 environment/report；不要写共享全局配置。该函数和示例见 [业务接入说明](BUSINESS-AGENTS.zh-CN.md)。
2. 业务 provisioner 用准备好的环境、目录、工具网关和真正的 OS 沙箱启动/分配 serve 实例。**新 session 或 directory 参数本身不是沙箱**。已运行的共享 daemon 不会因为客户端传 environment 就获得这些环境变量；需要按实际版本验证配置加载/重载，不能复用未确认的旧实例。
3. 使用客户端与日志对象调用下述流程。`payload` 必须包含本次公开输入、交付文件、tool_patches、固定模型/工具环境版本，确保输入变化时不误用缓存。禁止把参考答案、TEST诊断或秘密放入公开输入。

```python
from harnesslens.harnesses.business_serve import (
    BusinessRunJournal, OpenCodeServeClient, collect_result,
)

# 以下值由已有业务设施提供；模板保持空，不能用示例地址假装已经接好。
# prepared = prepare_received_harness(...)
# provisioner(...) -> isolated directory, serve URL, dedicated model proxy trace
client = OpenCodeServeClient(
    actual_serve_url, isolated_directory,
    password_env=actual_password_env, timeout=1200,
)
journal = BusinessRunJournal(
    private_journal_root,
    request_id=request["request_id"],
    harness_version=request["harness_version"],
    harness_digest=request["harness_digest"],
    payload=complete_public_execution_payload,
)
with journal.locked() as job:
    cached = job.cached_result()
    if cached is not None:
        return cached
    job.dispatch(
        client, question,
        provider=fixed_provider, model=fixed_model,
        command="harnesslens_run",  # prepared接收端提供的Command；业务自有入口按实测选择
    )
    result = collect_result(
        client, session_id=job.state["session_id"], identity=job.identity,
        api_calls_path=dedicated_actual_provider_trace,
        runtime_report=prepared["report"],
    )
    job.complete(result)
    return result
```

这是嵌入已有同步业务处理函数的核心流程；变量必须来自真实业务设施。
平台可将业务响应的 `harness_receipt_path` 映射为 `"harness_receipt"`，其他字段按 `answer`、`messages`、`api_calls`、`usage.total_tokens`、`runtime_report` 配置。模板起初留空，只有确认使用该返回结构才填写。
`collect_result` 当前收集指定主session；如业务使用子agent，需要业务侧关联子session、汇集对应trace并返回完整证据。不要丢弃子agent trace后声称全量采集。

## 中断、超时和恢复边界

- 成功：同一完整身份返回缓存，不再次调用模型；修改题目、组件或固定运行配置必须使用新的身份。
- 创建或执行超时/连接断开：journal记为`uncertain`，不自动重发。先用**业务自己的持久request查询**找回session，再经 `client.session` 获取真实对象、`job.reconcile_session` 校验目录/元数据，最后读取既有消息、trace并complete。
- 创建session的响应若丢失，可能存在孤立session。创建请求metadata含request身份；业务需实现持久查询/对账，不得无条件重新创建。辅助库不承诺跨网络exactly-once。
- 停止：`job.cancel(client)`只请求该session abort并记`cancellation_requested`。业务还必须确认工具子任务/队列结束，不能把HTTP超时或abort响应当成远端全量停止的证明。
- 拿不到原请求状态或trace不完整：保留现场并停止。没有“静默换session继续”或填零分的降级。
- 平台现有同步HTTP适配器不会自动轮询异步业务任务，也不自动调用业务取消接口。真实业务若返回job_id/202，需要将现有任务查询和取消接口对齐后再接这一协议；相关地址已留空，不猜测。
- OS沙箱与serve生命周期属于业务 provisioner；客户端不自动远程安装/放宽权限。工具网关不能指向平台本机localhost，评分器和参考材料只留平台宿主。

## FDA边界与尚未验证部分

当前 `FDABench.fingerprint()` 拒绝传入业务配置，这是有意的保护：现有FDABench的本地SQLite/文档工具、token范围和宿主评分器不能简单移交远程URL。
远程FDA需要独立的benchmark/tool-environment descriptor或业务适配器，向solver只提供公开问题与其允许的数据工具，平台仍负责原评分器及70/35固定划分。先前只有“URL”而没有同指纹工具环境的方案不具备正式运行条件。
`remote_fda_adapter`、业务工具连接、部署和验收回执留空；本次没有假造实现或放开原生守卫。CRM和自定义JSONL已有业务执行生命周期可以复用，远程FDA的专属环境仍待真实业务信息联调。

尚未在用户实际服务器验证：Linux namespace策略、真实业务鉴权/取消语义、serve配置重载和并发隔离、业务数据/工具同版本，以及整机重启后的恢复。完成这些前保持draft。
新增辅助模块不修改优化算法、模型、评分、训练测试划分或任何已完成实验的历史决策。
