# 执行模型与分析模型

每次启动必须明确选择两组连接；可以相同，也可以完全不同，不会默认共用一组。

- **执行**：运行 benchmark 中的问题，生成业务答案。
- **分析**：Discovery、Experience、Analyzer、Main Agent、Harness Editor，负责诊断、生成和修改候选。

## 在控制台选择模型

在服务器仓库根目录的私有 `.env` 中，每个模型连接配置一组地址、密钥和 API 协议。以下是两组示例：

```dotenv
HAI_PROVIDER_LOCAL_BASE_URL=http://127.0.0.1:8000/v1
HAI_PROVIDER_LOCAL_API_KEY=local-key
HAI_PROVIDER_LOCAL_API=chat_completions

HAI_PROVIDER_ANALYSIS_BASE_URL=https://models.example/v1
HAI_PROVIDER_ANALYSIS_API_KEY=replace-with-your-key
HAI_PROVIDER_ANALYSIS_API=responses
```

更换 `PROVIDER_` 后面的别名可添加更多连接。别名由大写字母、数字和下划线组成。控制台打开新建实验时，服务器用各自的密钥请求 `GET <BASE_URL>/models`，按返回的模型名称列出选项。多个连接返回同名模型时，选项会附上连接别名。只有部分模型服务提供模型列表接口，此时可在私有文件中用例如 `HAI_PROVIDER_LOCAL_MODELS=model-a,model-b` 手动补充。目录查询只读取模型列表。

随仓库发布的 Runtime profile 提供 benchmark 与运行参数。选择 profile 后，在前端分别选择执行和分析模型。服务端保存选定模型、连接地址与协议，密钥值始终由私有环境提供。公司业务 Agent 的执行模型仍由业务服务管理。

## 从命令行启动

命令行可在 `.env` 显式设置两组 `HAI_EXECUTION_{MODEL,BASE_URL,API,API_KEY}` 与 `HAI_ANALYSIS_{MODEL,BASE_URL,API,API_KEY}`。完整键名和模型 ID 示例：

```dotenv
HAI_EXECUTION_MODEL=local/model-a
HAI_EXECUTION_BASE_URL=http://127.0.0.1:8000/v1
HAI_EXECUTION_API=chat_completions
HAI_EXECUTION_API_KEY=local-key
HAI_ANALYSIS_MODEL=analysis/model-b
HAI_ANALYSIS_BASE_URL=https://models.example/v1
HAI_ANALYSIS_API=responses
HAI_ANALYSIS_API_KEY=replace-with-your-key
```

也可复制 Runtime profile 为忽略提交的 `*.local.toml`，再添加两张模型表。下面展示其中一张：

```toml
[models.analysis]
model = "analysis/model-b"
api = "responses"
base_url_env = "HAI_PROVIDER_ANALYSIS_BASE_URL"
api_key_env = "HAI_PROVIDER_ANALYSIS_API_KEY"
```

模型 ID 为 `provider/model`，第一个斜线后的完整名称传给上游。显式模型表还可以用 `base_url` 字段填地址，密钥始终用 `api_key_env` 引用。直接运行原算法 CLI 时可用 `--models-config` 指定含两张表的私有文件。配置或所选连接地址变化后使用新实验编号，单独轮换密钥不改变实验指纹。

## 思考和输出预算

可在实验 profile 的 `[environment]` 或私有环境文件按角色设置。下面使用支持 `thinking.type` 的 Chat Completions 执行模型，以及 Responses 分析和评分连接。

```toml
[environment]
HAI_EXECUTION_THINKING = "enabled"
HAI_EXECUTION_MAX_OUTPUT_TOKENS = 16384
HAI_ANALYSIS_MAX_OUTPUT_TOKENS = 49152
HAI_JUDGE_REASONING_EFFORT = "low"
HAI_JUDGE_MAX_OUTPUT_TOKENS = 8192
```

输出预算也可在界面的 Advanced settings 设置。值为 0 时沿用各阶段默认。
Chat Completions 的 `*_THINKING` 支持 `enabled` 或 `disabled`，省略可沿用 provider 默认。Responses 通过 `*_REASONING_EFFORT` 指定推理力度，所选值须由模型支持。
FDA Judge 可以复用分析连接，同时使用独立的 `HAI_JUDGE_*` 生成设置。Responses 的输出预算包括推理 token。遇到截断可提高上限，或对支持的模型降低推理力度。

## HTTP / Python 业务 Agent

业务服务自己管理执行模型，平台不能通过改一个模型字段改变远程模型。此时显式配置：

```toml
[models.execution]
managed_by = "business_agent"

[models.analysis]
model = "analysis/model-b"
api = "responses"
base_url_env = "HAI_ANALYSIS_BASE_URL"
api_key_env = "HAI_ANALYSIS_API_KEY"
```

同时指定已有的 `agent_config`。平台只调用业务接口和获取 trace；分析调用和记录保留在平台端。没有 `agent_config` 时不能选择 `business_agent`。

## Trace 与验证

分析和原生执行分别启动本机记录代理，代理只持有对应角色的上游凭据；OpenCode 子进程只获得本机代理占位 token。Chat Completions 保持原协议转发；Responses 保持原生 `input`、`instructions`、reasoning、tool item 和最终 response，不转换成 Chat 格式。两者继续保留完整 API 请求、响应和 token 用量。Responses 不注入不受支持的 `seed`，模型随机性由 provider 决定；任务配对及接受规则不变。
