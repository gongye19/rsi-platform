# 基准数据准备

平台内置已配置的 CRM、FDABench 和 DataClawBench，并支持配置驱动的自定义 JSONL benchmark。FDABench
数据在服务器上用 `scripts/prepare_fdabench.py` 本地准备，详见
[FDABench 指南](FDABENCH.zh-CN.md)。DataClaw 的 116 道题用 [离线准备指南](DATACLAW.zh-CN.md)。
自定义 JSONL benchmark 见
[benchmark 适配](BENCHMARK-ADAPTERS.zh-CN.md)。Agent 运行时是外部依赖，
**不随本仓库分发**。

配好之后先体检，再跑实验：

```bash
.venv/bin/python scripts/check_env.py --cell fdabench
```

---

## Agent 运行时

被迭代的 harness 本身也是外部依赖。至少装一个：

| harness | 安装方式 | 定位方式 |
| --- | --- | --- |
| **opencode** | 官方安装脚本 | 显式 `HAI_OPENCODE_BIN` → 项目固定 runtime → `PATH` → `OPENCODE_PREFIX` |
| **codex** | 官方 CLI | `PATH`；模型目录缓存来自 `HAI_CODEX_MODELS_CACHE`（默认 `~/.codex/models_cache.json`） |
| **pi** | `npm install @earendil-works/pi-coding-agent` 到 `<repo>/.pi-agent` | `PI_AGENT_BIN`，否则 `<repo>/.pi-agent/node_modules/.bin/pi` |

pi 还有一处额外作用：Harness Query 会读 npm 包自带的文档
（`.pi-agent/node_modules/@earendil-works/pi-coding-agent/docs/`）作为
`local_documentation` 证据。未安装 Pi 时无法运行依赖其架构探查的测试。

opencode 与 codex 的官方文档快照已经 vendored 在 `assets/docs_cache/`，无需联网。

---

## 隔离说明

CRM、FDABench 和 DataClaw 的原生 OpenCode 执行采用任务级沙箱：
每个任务独立工作目录，GT 文件锁在沙箱外，verifier 在沙箱外校验。

## 当前支持范围

CRM Arena Pro 使用 13 道题和只读 PostgreSQL，见 [CRM 接入说明](CRM.zh-CN.md)。FDA 见 [数据准备说明](FDABENCH.zh-CN.md)。DataClawBench 使用固定的 81 道 TRAIN 和 35 道 TEST，见 [离线准备指南](DATACLAW.zh-CN.md)。自有题库可按 [适配标准](BENCHMARK-ADAPTERS.zh-CN.md) 接入。
