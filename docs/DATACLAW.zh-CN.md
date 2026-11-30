# DataClawBench · 116 道题

HarnessLens 的 `dataclaw` 使用固定的 81 道 TRAIN 和 35 道 TEST。前端将 116 道题显示为一套题库。
`configs/dataclaw_split.json` 记录上游提交和题号。题号包含原分类，因为不同分类会复用原始编号。

## 准备数据和模型连接

仓库自带普通 gzip 运行包 `benchmarks/dataclaw/dataclaw-116.tar.gz`。服务器拉取仓库后，安装运行依赖并执行以下命令即可解包，无需解密密钥或再次访问上游。

```bash
uv pip install --python .venv/bin/python -e '.[dataclaw]'
.venv/bin/python scripts/prepare_dataclaw.py
```

脚本校验包与划分指纹，解出 116 道题、宿主参考答案、18 张 DuckDB 表和台账拼音索引。
可以将准备好的 `benchmarks/dataclaw/data` 目录复制到离线机器。也可以用 `HAI_DATACLAW_ROOT`
指定服务器上的数据目录。完全断网部署时，提前安装 OpenCode、DuckDB wheel 和系统依赖，并配置本地模型服务。
如需从上游重新构建，可在联网准备机用 `--archive` 指向固定提交的源归档。脚本也会校验 Git LFS 文件。

在服务器私有 `.env` 配置[模型目录](model-connections.zh-CN.md)，然后在控制台选 `dataclaw.toml` 和所需模型。
执行和分析模型都支持外部 API、内网端点或本地服务。密钥由私有环境文件提供。无鉴权的本地服务器也可用任意非空占位值。
题目只依赖本地数据。OpenCode 执行进程通过宿主代理调用模型，用工作区内的 DuckDB 和本地检索工具取证，且无法直连网络搜索。

子进程环境读取以下已有配置字段：

```bash
HAI_EXECUTION_MODEL=local/<execution-model>
HAI_EXECUTION_API=chat_completions
HAI_EXECUTION_BASE_URL=http://127.0.0.1:8000/v1
HAI_EXECUTION_API_KEY=<local-value>
HAI_ANALYSIS_MODEL=local/<analysis-model>
HAI_ANALYSIS_API=chat_completions
HAI_ANALYSIS_BASE_URL=http://127.0.0.1:8001/v1
HAI_ANALYSIS_API_KEY=<local-value>
```

直接运行 `scripts/check_env.py --cell dataclaw --harness opencode` 时使用这两组变量。
CLI 可沿用角色环境变量，也可用私有 profile 的 `base_url_env` 和 `api_key_env` 指向服务器配置。
两种方式都可共用一个模型服务。上面的地址、模型名称和鉴权值是占位示例，需替换后使用。

## 任务与评分

执行模型通过工作区的本地命令查看表结构、执行只读 SQL、检索政策原文和指标口径。原始 CSV 的值以文本保留。
英文题遇到拼音企业名时，可用 `company` 子命令按拼音前缀查中文名称和企业代码。
宿主侧评分比较上游参考答案，规范化数值、判断词和实体名称。该评分给出 0 或 1，汇总为 pass@1；
它是 HarnessLens 的离线规则评分，和上游使用模型 Judge 的分数口径不同。规则评分无需第三个模型。
题目文本沿用上游，使用统一的简短回答格式，避免把原始题目和答案格式提示中的矛盾一起交给执行模型。
参考答案仅留在宿主。TRAIN 探索器只接收所选 TRAIN 问题，TEST 由冻结后的 Harness 执行。
