# Harness Git 仓库接入规范

每个业务可以提供自己的 GitHub 或 GitLab 仓库。该仓库存放业务可加载的 Harness 原生文件和正式发布记录。实验平台从仓库读取基线，试跑候选留在平台本地，人工审核后才把正式版本推回登记的仓库。业务正式部署按发布 tag 同步。

## 交付清单

| 项目 | 提供内容 |
| --- | --- |
| 仓库地址 | 可访问的 Git clone 地址。私有库通过 Git 凭据或 SSH 接入，地址中使用无凭据的形式。 |
| 归属 | 业务 ID、Harness ID、业务中负责加载它的槽位。三者与业务 API 的能力回执一致。 |
| 初始基线 | 已提交的原生 Harness 文件及稳定 tag 或完整 commit SHA。业务已在运行的版本，也可由能力接口回报实际启用的 SHA。 |
| 运行身份 | 实际 Runtime 家族、精确版本、发行物摘要。从业务实际部署取得，用于校验原生文件适用的版本。 |
| 权限 | 平台试跑身份能读取仓库和相关引用。人工发布身份能向约定的发布分支和发布 tag 写入。业务部署身份拥有读取权限。 |

业务可把现有原生文件和加载路径交给平台协助打包。组件 ID 和字段选择器由平台内置 Runtime 映射确认。将同一 Runtime 用于多个不同业务时，各业务仍有各自的 Harness 文件和基线。

## 仓库布局

采用以下目录结构。单业务独立仓库和多个 Harness 共用的仓库都能使用同一套规则。

```text
businesses/
  invoice-service/
    invoice/
      harness.json
      files/
        project/AGENTS.md
```

`files/` 的路径按实际 Runtime 加载方式组织。上例使用 OpenCode 项目规则。这里存放业务实际加载的全套 Harness 文件。每套支持 1–128 个 UTF-8 普通文件，单文件最多 64 KiB，清单索引与目录内容一致。更换 Runtime 版本或制品后，按实际部署重新登记基线，即使原生文件相同也要更新 Runtime 身份。

`harness.json` 由平台按 `rsi.git-harness.v2` 生成。它包含 `business_id`、`harness_id`、`runtime`、完整文件索引、原生资源索引及 `origin`。首次接入时可用 `rsi git-seed <登记说明.json> <原生文件目录> <本地检出目录>` 生成基线清单和文件，再提交到仓库并创建初始 tag。以下是登记说明示例，发行物摘要应替换为部署环境中的实际 SHA-256。

```json
{
  "business_id": "invoice-service",
  "harness_id": "invoice",
  "runtime": {
    "family": "opencode",
    "version": "1.18.32",
    "artifact_digest": "REPLACE_WITH_DEPLOYED_RUNTIME_SHA256"
  },
  "files": ["project/AGENTS.md"],
  "resources": [
    {"component": "instructions_rules", "path": "project/AGENTS.md", "selector": []}
  ]
}
```

## 版本、发布和回滚

| Git 引用 | 约定 |
| --- | --- |
| `refs/tags/harness/<业务 ID>/<Harness ID>/<版本>` | 初始基线可用 `v0`。验收后的正式版本使用新 tag。每个 tag 固定对应一个提交。业务启动加载已验收的 tag。 |
| `refs/heads/releases/<业务 ID>/<Harness ID>` | 平台追加正式发布提交。仓库的默认分支由仓库负责人管理。 |
| `refs/tags/harness-baselines/<业务 ID>/<Harness ID>/<SHA>` | 当本轮基线无法从正式分支历史取回时，平台随发布保留其固定引用。 |

发布需要远端支持原子 push，使正式分支和对应 tag 一起更新。将正式分支和上述固定 tag 的写权限限定到发布身份，禁止重写已发布 tag。平台记录候选、本轮基线和验收来源。修改正式 Harness 时创建新版本，回滚时把业务启动配置改为上一发布 tag 并重启。

业务实验服务按请求收到全量候选文件，通常只需要为每次任务创建独立临时目录。Git 仓库的读取权限由平台试跑环境以及业务正式部署进程分别配置。Trace、逐题评分和额外实验日志保留在实验平台侧。
