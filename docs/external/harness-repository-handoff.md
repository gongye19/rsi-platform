# Harness Git 仓库接入指南

每个业务建一个独立的 Harness 仓库，例如 `battery-agent-harness`。业务可以把它检出到 `battery-agent/harness/`。每个分支根目录放一套完整的 Harness。平时修改规则、Skill、Agent 或插件，通过 commit 和 tag 管理版本。需要同时维护两套 Harness 时，再给第二套分配独立的 Harness ID 和发布分支。

## 目录怎么放

使用 OpenCode 时先对照[各版本的文件位置和配置字段](opencode-harness-template.md)。

以 OpenCode `1.18.31` 和 `1.18.32` 的项目布局为例。交付时保留业务实际使用的 Harness 文件及其依赖的相对路径。

```text
battery-agent/harness/
├── harness.json
├── AGENTS.md
├── opencode.json                               # 或 opencode.jsonc
└── .opencode/
    ├── agents/<agent-id>.md
    ├── skills/<skill-id>/SKILL.md
    ├── commands/<command-id>.md
    ├── tools/<tool-id>.ts
    └── plugins/<plugin-id>.ts
```

目录树展示文件的放置位置。MCP、权限、上下文压缩等能力通过 `opencode.json` 或 `opencode.jsonc` 的配置字段设置。

业务准备原生文件并提供实际的加载方式。配置引用的本地文件按原相对路径一起提交。把鉴权凭据通过部署环境提供。

### 仓库里可以放什么

仓库根目录就是业务的项目目录。除 `harness.json` 外，仓库里的每个文件都属于这套 Harness：平台会把它们原样带进每个候选和发布版本，试跑时业务临时目录里的内容与仓库检出一致。`README.md`、`LICENSE`、`.gitignore` 这类说明文件可以放，算法不会修改它们。

平台读取基线时逐个检查文件，任何一个不符合下表就整体失败，报错会写出文件路径和原因。

| 规则 | 可以 | 不可以 |
| --- | --- | --- |
| 普通文本文件 | `AGENTS.md`、`README.md`、`package.json`、`.opencode/tools/sum.ts` | 图片、PDF、`.DS_Store` 等二进制文件 |
| Git 模式为普通文件 | 不带可执行位的文件 | 符号链接、带可执行位的脚本、子模块 |
| 单个文件最多 64 KiB | 配置和说明文件 | 较大的锁文件或数据文件 |
| 每版 1–128 个文件 | | 没有文件，或超过 128 个 |
| 路径每段只含字母、数字、`_`、`.`、`-`，整条路径最多 300 个字符 | `references/refund-rules.md` | 带空格或中文的文件名，名为 `.git` 的目录 |
| 路径不区分大小写也互不重复 | | 同时存在 `AGENTS.md` 和 `agents.md`，或一个名字既是文件又是目录 |

两个位置由平台解释，不能挪作他用。根目录的 `harness.json` 是清单，不进入候选。根目录的 `skills/<skill-id>/SKILL.md` 是独立的 Skill 根目录，项目内的 Skill 放在 `.opencode/skills/` 下。

提交前可以在本地运行 `rsi discover <实验.toml>` 确认平台能读取这版基线。

### 配置文件的注释

`opencode.jsonc` 里的注释和排版在发布版本中保留。算法修改某个字段时，平台只替换该字段的值。不含注释的 `opencode.json` 被修改后按规范化的单行 JSON 写回。

## Harness 清单

`harness.json` 放在仓库根目录，登记这套 Harness 的归属和适用运行时。下面是 OpenCode `1.18.32` 的完整示例。

```json
{
  "format": "rsi.git-harness.v3",
  "business_id": "battery-agent",
  "harness_id": "opencode",
  "runtime": {
    "family": "opencode",
    "version": "1.18.32"
  }
}
```

平台从所选 commit 读取原生文件，并按运行时识别组件。日常改规则、增删 Skill 或调整配置时，直接提交对应文件。更新业务 ID、Harness ID 或适用运行时时，同步更新清单。已发布的旧版清单可继续使用原 tag 加载。

## 第一次怎么推

1. 建一个空的私有 Harness 仓库。把当前实际运行的基线文件整理到 `battery-agent/harness/`，按上面的示例准备 `harness.json`。也可以把目录和运行时信息交给平台生成清单。
2. 在 `battery-agent/` 下执行下面的命令。按实际情况换掉仓库地址、业务 ID 和 Harness ID。

```sh
repo="git@github.com:your-org/battery-agent-harness.git"
branch="releases/battery-agent/opencode"
baseline_tag="harness/battery-agent/opencode/v0"

git init --initial-branch="$branch" harness
git -C harness remote add origin "$repo"
git -C harness add --all
git -C harness commit -m "Seed the current Battery Agent Harness"
git -C harness tag "$baseline_tag"
git -C harness push --atomic origin "HEAD:refs/heads/$branch" "refs/tags/$baseline_tag"
git -C harness rev-parse HEAD
```

3. 把仓库地址、业务 ID、Harness ID、加载槽位、初始 tag 或完整 commit SHA 发给平台。业务能力接口报告实际运行时的家族、精确版本和制品 SHA-256。平台开跑时校验运行时，并记录实际使用的基线 commit SHA。

业务更新基线后，可推送新的基线 tag，例如 `harness/battery-agent/opencode/baseline-r2`。沿用旧版清单的仓库，可以在新基线 commit 中把清单换成上面的格式。平台验收并人工发布后，会推进对应的发布分支并创建新 tag。为平台配置仓库读取权限，并为发布身份开放该发布分支及 tag 的写权限。已发布 tag 应保持指向原 commit。

## 之后怎么拉、切换和回滚

业务部署配置记录**运行时版本和 Harness tag**。首次部署到新的工作目录时，先检出这个仓库。已有仓库时，从 `fetch` 开始。下面以正式版本 `r003` 为例。

```sh
repo="git@github.com:your-org/battery-agent-harness.git"
tag="harness/battery-agent/opencode/r003"

git clone --no-checkout "$repo" harness
git -C harness fetch origin "refs/tags/$tag:refs/tags/$tag"
git -C harness switch --detach "refs/tags/$tag"
git -C harness rev-parse HEAD
```

在部署前确认运行时与该版本的 `harness.json` 一致，然后让业务启动器从 `battery-agent/harness/` 加载，并重启服务。如果业务原本从其他目录读配置，上线时要同步更新实际加载路径。业务用能力接口回报实际加载的 commit SHA。回滚时，把 `tag` 改为上一个已部署版本，重复拉取和切换步骤。跨 OpenCode 版本或跨框架回滚时，同时切回与该 tag 配套的运行时。若使用 RSI 发布接收器，在部署配置中把 `BUSINESS_RSI_HARNESS_VERSION` 设为正式版本号（如 `r003`），重启时由接收器校验和加载。

## 什么时候开另一个分支

一次性升级 OpenCode 时，可以沿用 `releases/battery-agent/opencode`，用新 tag 记录新版本，保留旧 tag 供回滚。需要并行维护 OpenCode 旧版和新版，或需要在保留 OpenCode 的同时试验另一种框架时，在同一个仓库为第二套 Harness 建立自己的 ID 和分支，例如 `releases/battery-agent/opencode-v2`。按首次推送的方式准备该分支的根目录、清单和初始 tag，每个分支独立发布。业务部署仍只加载本次选定的一套。

实验期间，候选文件按请求发给业务，由业务在独立的运行目录加载。正式部署的 `harness/` 目录只在业务切换版本时更新。
