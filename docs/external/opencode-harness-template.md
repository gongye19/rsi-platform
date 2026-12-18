# OpenCode Harness 目录与版本对照

按业务实际运行的 OpenCode 版本选择字段。用独立 Git 仓库交付，默认工作分支为 `work`。仓库根目录对应业务项目目录，保留文件间的相对引用。

```text
项目目录/
├── harness.json                  # 平台清单，放在仓库根目录
├── AGENTS.md
├── opencode.json                 # 或 opencode.jsonc
└── .opencode/
    ├── agents/<agent-id>.md
    ├── skills/<skill-id>/SKILL.md
    ├── commands/<command-id>.md
    ├── tools/<tool-id>.ts         # 1.18.31 / 1.18.32
    └── plugins/<plugin-id>.ts     # 2.5.1 也可使用插件包目录
```

清单示例如下。将 `harness_id` 换成双方约定的标识，`runtime.version` 填实际版本。

```json
{
  "format": "rsi.git-harness.v3",
  "harness_id": "opencode",
  "runtime": {"family": "opencode", "version": "1.18.32"}
}
```

除清单外，只提交业务实际加载的文件及其依赖，密钥由部署环境提供。项目配置可位于根目录或 `.opencode/`。使用 `OPENCODE_CONFIG` 或 `OPENCODE_CONFIG_DIR` 时沿用指定的位置。已有的单数目录如 `agent/`、`command/`、`plugin/` 按实际加载方式保留。

## 各版本共用

- 项目规则写在适用目录的 `AGENTS.md`。`instructions` 引用额外指令，`references` 指定本地目录或 Git 来源。
- Agent 的 Markdown 文件头填写 `description` 和 `mode`，正文写提示词。`default_agent` 指定默认 Agent。
- Skill 文件头填写 `name` 和 `description`，名称与目录一致。正文按需加载。命令模板按 `/<command-id>` 调用。
- 工具和插件模块可以使用 `.ts` 或 `.js`。保留工具描述、参数、实现、实际依赖和 Hook 注册。

## 按版本选择配置

| 位置 | 1.18.31 / 1.18.32 | 2.5.1 |
| --- | --- | --- |
| 提示与步数 | `agent.<id>.prompt`、`agent.<id>.steps` | `agents.<id>.system`、`agents.<id>.steps` |
| 额外 Skill 来源 | `skills.paths`、`skills.urls` | `skills` 数组 |
| 命令模板 | `command.<id>.template` | `commands.<id>.template` |
| 工具和插件 | `tools/` 或 `tool/` 中的工具模块，`plugins/` 中的插件，配置键 `plugin` | 在插件中注册工具与 Hook，支持 `plugins/<包名>/index.ts`，配置键 `plugins` |
| MCP | `mcp.<id>` | `mcp.servers.<id>` |
| 模型与提供商 | `model`、`small_model`、`provider` | `model`、`providers` |
| 权限 | `permission`、`agent.<id>.permission` | `permissions`、`agents.<id>.permissions` 数组 |
| 媒体与快照 | `attachment`、`snapshot` | `media`、`snapshots` |

已有 `compaction`、`tool_output`、`formatter`、`lsp`、`shell` 和 `experimental` 按业务实际配置保留。目录能被 Runtime 加载的范围可能更广，平台本轮允许修改的资源以 `rsi preflight` 的 `selection` 为准。
