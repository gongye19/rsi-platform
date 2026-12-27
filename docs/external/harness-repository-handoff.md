# Harness Git 仓库接入指南

每个业务建一个独立的 Harness 仓库，例如 `battery-agent-harness`。业务可以把它检出到 `battery-agent/harness/`。保留 `main` 作为模板，业务和平台共同维护 `work`。分支根目录就是一套 Harness。

## 目录怎么放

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

推送后由平台执行组件发现，核对原生文件和运行时版本。

### 配置文件的注释

`opencode.jsonc` 里的注释和排版在发布版本中保留。算法修改某个字段时，平台只替换该字段的值。不含注释的 `opencode.json` 被修改后按规范化的单行 JSON 写回。

## 哪些信息放在哪里

| 位置 | 记录内容 | 示例 |
| --- | --- | --- |
| 分支 | 并行维护的工作线 | `main` 放模板，`work` 放实际配置 |
| Tag | 值得保留的快照，全仓库共用一套编号 | 初始 `v0`，之后 `v1`、`v2` |
| Commit | 写清改动和原因。Git 记录作者、时间、父提交和完整 SHA | `核对发票时先确认扣减金额` |
| `harness.json` | 清单格式、稳定标识、运行时及最近一次平台发布的实验摘要 | 首次接入只填基础信息 |

`harness.json` 放在根目录。业务归属由平台绑定仓库时登记。下面的 `opencode` 是此例的 Harness ID，首次接入时与平台约定，之后保持稳定。

```json
{
  "format": "rsi.git-harness.v3",
  "harness_id": "opencode",
  "runtime": {
    "family": "opencode",
    "version": "1.18.32"
  }
}
```

业务提供四个必填值，即 `format`、`harness_id`、`runtime.family`、`runtime.version`。第五个值 `business_id` 可省略，填写时必须和仓库登记一致。业务无需手填实验信息。

Workflow 实验验收后生成完整的本地 `harness/` 目录。人工运行 `publish.py` 时，脚本保持各组件原样，将目录清单转换为仓库约定的精简格式，自动生成五项 `experiment` 摘要。以下是一次本地联调结果。

```json
{
  "format": "rsi.git-harness.v3",
  "harness_id": "opencode",
  "runtime": {
    "family": "opencode",
    "version": "1.18.32"
  },
  "experiment": {
    "run_id": "search",
    "optimizer": "gepa@v1",
    "benchmark": {
      "id": "battery",
      "version": "wf-89817c50560b4bd24120bfe08f0b8bbf31a34fb307e31b3ef0385b4d1d6d2d0e"
    },
    "baseline_commit": "3b642e21a20de24722ce8a9ebddd91e0a0e54e5e",
    "candidate_id": "89fd658a85aba713b97251ec983b632b5c3ce95f2fb505ef780cc93e5f53eeaf"
  }
}
```

`benchmark.version` 标识整份题集快照。实验锁的 `benchmark.snapshot.source_version_id` 给出唯一来源版本，快照内所有题目均与它一致。发布文件通过快照引用追溯来源。`baseline_commit` 记录基线提交，`candidate_id` 标识本次采用的候选。历史 Tag 按原格式核对。独立固定题包若有全局版本，仍可附带该字段。

日常改 Skill 或规则只提交改动的文件。升级 OpenCode 时同步更新 `runtime.version`。普通升级沿用原分支。需要并行维护两套时，另开分支，例如 `opencode-2`，分配新的 Harness ID，并让平台登记对应分支和运行时。

## 第一次推送

以下命令假设远端已有模板 `main`，尚无 `work`。从业务项目目录执行，先把当前使用的原生文件和清单整理在独立的 `harness/` 目录。目录已有 Git 历史时保留它，检查远端地址后从现有提交建立 `work`。

```sh
repo="git@github.com:your-org/battery-agent-harness.git"
git init -b work harness
git -C harness remote add origin "$repo"
git -C harness status --short
git -C harness add --all
git -C harness diff --cached --stat
git -C harness commit -m "保存当前业务基线"
git -C harness tag v0
git -C harness push --atomic -u origin work refs/tags/v0
git -C harness rev-parse HEAD
```

若仓库全新，可先在单独的模板目录创建 `main`，提交模板并推送，再按上面的步骤导入业务基线。若从现有模板起步，在空目录执行 `git clone --branch main "$repo" harness` 和 `git -C harness switch -c work`，替换成实际文件、清理不用的示例，再从检查状态开始。不要把密钥、依赖缓存和运行日志提交到仓库。

把仓库地址、业务 ID、Harness ID、加载槽位和初始 SHA 或 Tag 交给平台。平台需要读取仓库，发布身份还需要推送工作分支和新 Tag 的权限。建议在 Git 托管端保护 `main`，禁止强推工作分支、移动或删除已发布的 Tag。

## 临时测试和保存修改

临时测试可以只在本地改文件。想留记录时，直接提交并推送即可。以下命令均在 `harness/` 内执行。

```sh
git status --short
git add .opencode/skills/invoice-check/SKILL.md
git diff --cached
git commit -m "缺少扣减金额时先询问用户"
git push origin work
```

想定版时再打 Tag。先用 `git fetch origin --tags` 和 `git tag --list 'v*' --sort=-version:refname` 检查全仓库最新编号。假设已有 `v0`，且当前提交就是要保留的版本：

```sh
git tag v1
git push origin refs/tags/v1
```

如果业务与平台同时推送导致冲突，保留本地提交，拉取远端变化，检查差异并重新验证。不要强制推送或复用已存在的 Tag。

## 平台如何接手

Workflow 实验在 `[baseline]` 中显式指定 Git 标签或完整提交号，预检读取并锁定基线。每道题的来源版本决定业务环境，本次上传的候选 Harness 优先于该环境中原有的 Harness。

独立固定题包使用业务能力接口 `GET /v1/capabilities`，该接口返回实际加载版本的完整 SHA 和工作区状态。

```json
{
  "active_harness": {
    "git_commit": "0123456789abcdef0123456789abcdef01234567",
    "dirty": false
  }
}
```

真实工作目录可用 `git status --porcelain --untracked-files=normal` 检查改动，包括暂存区和未跟踪文件。工作目录与实际加载版本不一致时，也要报告 `dirty: true`。平台会暂停开跑。保存并推送、重新加载后再试，或恢复到已提交版本。只有已提交但没推送时，Git 可能显示干净，仍需确保远端能读取该 SHA。

独立固定题包默认按实际加载的 SHA 取基线。实验候选留在平台本地。验收通过且人工决定发布后，平台才会同时更新工作分支和新 Tag。若分支已被业务推进或删除，平台停止发布并保留实验结果。请在新基线上重新验证。

平台提交的 `RSI-Run` 可用来查询实验。业务改动后保留的 `experiment` 仅说明上次发布。正式接收器会核对当前提交和附注 Tag 中的验收凭据。业务普通 Tag 可以用于基线、手动部署和回滚。使用平台的正式发布接收器时，只能选择与当前运行环境匹配且通过验收的版本。

## 拉取、切换与回滚

首次在另一台机器部署时执行 `git clone --branch work "$repo" harness`。以后在 `harness/` 内先确认本地改动已保存，再拉取最新工作分支。

```sh
git status --short
git fetch origin --tags
git switch work
git pull --ff-only origin work
git rev-parse HEAD
```

固定版本时，按需执行以下两种切换命令之一。即使没有 Tag，也可以用已经推送的完整 SHA。

```sh
git switch --detach refs/tags/v1
# 或 git switch --detach <完整提交SHA>
git rev-parse HEAD
```

切换后核对 `harness.json`、匹配相应 OpenCode 版本，从该目录重新加载并检查接口回报的 SHA。回滚时选择旧 Tag 或 SHA。需要继续开发时切回 `work`。平台正式发布接收器使用 `BUSINESS_RSI_REPOSITORY` 和 `BUSINESS_RSI_HARNESS_VERSION`，将后者设为已验收版本（如 `v2`）并重启。切换版本不会移动远端分支。
