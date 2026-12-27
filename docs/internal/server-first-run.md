# RSI CLI 操作指南 · 公司内网服务器

首次接入按第 1、2 节安装并配置。以后进入项目根目录执行 **`rsi run`** 即可。运行自动预检，发布由审核人单独发起。

下文以 Linux、GEPA 和已有的发票测试服务为例。实验机运行 RSI 和算法容器。业务服务负责加载候选、运行 OpenCode、查库和调用业务模型。

## 1. 领到服务器后安装 CLI

1. 运维在实验机上提供 Python 3.11+、uv、Git、Docker 和可写的持久化目录。运行账号要能使用 Docker，访问业务测试 API、Harness Git、反思模型和选用的题包、评分服务。外网受限时先按下文的[封闭内网配置](#封闭内网)准备依赖。
2. 业务与评测负责人按[交接单](../external/README.md)提供测试接口、已推送的 Harness 基线和带评分规则的题包。确认候选隔离且允许重复执行。实验账号只需 Harness 仓库读权限，写权限留给发布账号。

用实际运行实验的账号登录服务器。把示例地址换成公司托管的 **RSI 平台代码仓库** 地址。以下假设内网镜像保留了 `rsi-platform-v2` 分支。已有代码时进入项目根目录，从 `uv tool install .` 开始。

```sh
git clone --branch rsi-platform-v2 https://git.example.invalid/team/rsi-platform.git
cd rsi-platform
uv tool install .
rsi
```

看到命令列表即安装成功。uv 已为当前账号创建独立环境，无需再执行 `uv sync`。若找不到 `rsi`，执行 `uv tool update-shell` 后重新登录。平台升级后在新版代码根目录用 `uv tool install --reinstall .` 更新 CLI。改 TOML 无需重装。

## 2. 填好两份配置

平台模板每个环境复制一次。实验模板按[算法和业务实际运行的 Harness 版本](../../README.md)选一份。下例使用 GEPA v1 和 OpenCode 1.18.32，在仓库根目录执行。`cp -n` 会跳过已有文件。

```sh
cp -n configs/platform.example.toml configs/platform.toml
cp -n configs/experiments/gepa/v1/opencode/1.18.32.example.toml configs/experiment.toml
```

### 环境配置 `configs/platform.toml`

[平台模板](../../configs/platform.example.toml) 每个环境配一次。打开刚复制的 `configs/platform.toml`，按行内注释替换示例值。每个双括号区块登记一项，用 `name` 起短名，例如业务用 `benchmark = "payable"` 关联同名题包。

| 配置位置 | 填什么 |
| --- | --- |
| `[storage]` | 运行账号能写入的持久化目录，例如 `/srv/rsi/state`。 |
| `[[business]]` | 业务测试 API 根地址、部署版本、Agent 标识、槽位及实际 OpenCode 版本。 |
| `[[repo]]` | 业务 Harness 的 Git 地址、读取权限和授权范围。`repo = "main"` 引用仓库短名，工作分支默认 `work`。 |
| `[[benchmark]]` | 实际题包版本和解压目录或[导出地址](#远程题包)。仓库自带的发票样例仅用于示范。 |
| `[[worker]]` | 反思模型的网关前缀和模型名。业务 Agent 自己调用的模型由业务端配置。 |

业务鉴权[尚待确认](../external/README.md)。示例用 `RSI_INVOICE_TOKEN` 提供 Bearer 凭据，确认无需令牌后可删除业务的 `token_env`。模型网关的 `RSI_REFLECTION_TOKEN` 单独配置。用公司密钥管理工具注入变量，TOML 只写变量名。相对数据路径从平台 TOML 所在目录解析。

### 实验配置 `configs/experiment.toml`

模板的 `components` 数组列出全部可选组件。GEPA v1 有 3 类，RRSI v1 有 7 类。默认只启用 `system_prompt`。取消所需行的注释即可多选，把不需要的行注释掉。

数组中的 `"skills"` 只改已有技能。使用下表任一模式时，请将数组里的 `"skills"` 行注释掉。若只使用技能模式，删除整个 `components` 数组，保留 `[budget]`。

| 想做什么 | 模式 | 新增槽位 |
| --- | --- | --- |
| 只改已有技能 | `skills = "existing"` | 不填 |
| 保留已有技能，只新增 | `skills = "new"` | `skill_slots = 2` 表示最多新增两个 |
| 既改已有技能，也可新增。尚无技能时只新增 | `skills = "both"` | 同上 |

例如，已有两个技能，本轮允许改这两个，最多再新增三个。在 `[budget]` 之前写下面两行即可。

```toml
skills = "both"
skill_slots = 3
```

新增槽位默认 1 个。名称由平台分配，用途和内容由算法生成，未使用的槽位不创建文件。先确认业务支持加载新增技能。若还想优化系统提示词，保留 `components = ["system_prompt"]`。`rsi discover` 可查看已登记的资源，不派发试跑。

多业务时在顶层加 `business = "invoice"`。`expected_runtime` 只校验版本，需与平台的 `runtime` 一致。换算法或版本时从对应目录另选模板。调参和精确授权见[实验配置参考](experiment.md)。

## 3. 运行实验

在包含 `configs/` 的项目根目录执行下列命令。它会向测试服务派发任务并消耗模型额度。首轮想先核对预算和授权时，可选执行 `rsi preflight`，确认 `state=compatible` 并检查 `trial_budget` 和 `selection`。

```sh
rsi run
```

平台自动生成实验 ID、导入缺少的题包、确定 Harness 提交并拉取基线、核对编辑范围、准备算法源码和镜像、检查预算。预检通过后保存版本锁，开始搜索和验收。使用 [Workflow](experiment.md#从-workflow-选题) 时，实验者在 `[baseline]` 中指定标签或完整提交号，独立固定题包默认取业务当前加载的提交。

以下命令按需使用。

| 需求 | 命令 |
| --- | --- |
| 查看命令和帮助 | `rsi` 或 `rsi run --help` |
| 查看支持的运行时和算法 | `rsi catalog` |
| 查看这份基线有哪些可选组件 | `rsi discover` |
| 只做接入检查和依赖准备，检查后停止 | `rsi preflight` |
| 指定本轮实验配置 | `rsi run experiments/other.toml` |

## 4. 在服务器上查看结果

终端实时打印进度，结束后显示状态、试跑次数和结果目录。完成独立验收时还会显示题数、均分变化和得分下降的题数。默认目录是 `<state_dir>/runs/<run_id>/`。脚本可用 `rsi run --json` 或直接重定向 stdout，从 `output` 取目录。

| 状态 | 如何处理 |
| --- | --- |
| `accepted` 且 `archive_state=complete` | 候选已通过验收并在本机归档。查看 `validation-report.json` 中的逐题得分和 `changed_slots`，再检查 `harness/`。 |
| `no_upgrade` | 本轮结束。算法选回基线时会跳过独立验收，此时以 `ledger.sqlite3` 的 `experiments` 表 的原因字段为准。 |
| `failed` 或手动中断 | 查看失败步骤和日志。Ctrl+C 退出码为 130，重试前确认远端任务是否仍在执行。 |

**日常实验到此结束。** `rsi run` 把基线和候选分别保存在实验目录的 `candidates/<id>/` 中，远端 Harness 工作分支和 Tag 由发布命令更新。

## 5. 审核后手动发布（可选）

确认验收报告、文件改动和目标仓库后，从 RSI 源码根目录运行脚本。发布账号只需拿到完整的 `harness/` 和目标仓库写权限。把示例路径换成日志打印的 `directory`，版本号换成仓库下一个编号。以下假设已有最新 Tag `v1`。

```sh
python publish.py --harness /srv/rsi/state/runs/pilot-01/harness --repo "$HARNESS_REPO" --version v2 --message "更新发票金额核对规则"
```

将 `HARNESS_REPO` 设为目标仓库路径或 URL。脚本核验目录内容和远端基线，再向远端推送工作分支和新 Tag。业务方自行选择加载时机。使用正式接收器时，将 `BUSINESS_RSI_HARNESS_VERSION` 设为 `v2` 并重启。回滚时切回之前已验收的 Tag 并重启。[发布与回滚细节](runbook.md#git-仓库与版本规则)

## 两种按需配置

### 远程题包

在 `[[benchmark]]` 下保留 `name` 和 `ref`，用以下字段替换 `path`。仅远端评分需要 `grader_url` 和评分凭据。题目、评分规则或数据依赖变更时登记新版本，同一版本会复用已导入的快照。

```toml
url = "https://benchmark.example.invalid"
token_env = "PACKAGE_EXPORT_TOKEN"
grader_url = "https://grader.example.invalid"
grader_token_env = "GRADER_TOKEN"
```

### 封闭内网

运维通过公司镜像源或预置缓存提供 Python 包和构建工具。`uv tool install .` 默认按 `pyproject.toml` 解析依赖。需要按项目锁定依赖版本时，在安装步骤改用以下两行，更新时给第二行加 `--reinstall`。

```sh
uv export --locked --no-emit-project --no-hashes -o /srv/rsi/packages/rsi-constraints.txt
uv tool install --constraints /srv/rsi/packages/rsi-constraints.txt .
```

把算法源码包和匹配服务器架构的镜像导入实验机。GEPA 的源码摘要和 Docker 镜像引用见[版本清单](../../backend/rsi_platform/integrations/optimizers/plugins/gepa/releases/v1.toml)，Docker 必须能按清单中的完整 `image` 引用查到镜像。RRSI 可预置[自建镜像](runbook.md#rrsi-v1)。在平台 TOML 中只登记使用的算法。

```toml
[[artifact]]
ref = "gepa@v1"
source_archive = "/srv/rsi/packages/gepa-v1.tar.gz"

[[artifact]]
ref = "rrsi@v1"
source_archive = "/srv/rsi/packages/rrsi-v1.tar.gz"
sandbox_image = "sha256:替换为本机镜像完整ID"
```

## 失败时先看终端

例如出现 `步骤【连接业务服务】失败` 和 `Required environment variable RSI_INVOICE_TOKEN is empty`，请在运行 CLI 的账号环境中注入这个变量。看到文件名和行列号，先修正对应文件。启动前失败可能尚未创建实验目录。已产生目录时按提示查看 `run.log`、`ledger.sqlite3` 的 `experiments` 表 和 `diagnostic.json`。业务已接单时先确认远端任务和写操作，再重新运行。[故障排查](runbook.md#报错怎么读)
