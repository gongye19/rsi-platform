# 运行、Git 发布和回滚

从一个已接入的业务服务、一份提前划好 `train` 和 `val` 的 Benchmark、一套已登记的 Harness 基线开始。下面用 OpenCode 的 `project/AGENTS.md` 与原版 GEPA 演示。仓库可以使用业务自己的 GitHub 或 GitLab 地址。 [Harness 仓库接入规范](../external/harness-repository-handoff.md)

第一次运行可先按使用教程安装平台、填写配置、导入题包并准备算法。 [使用教程](../quickstart.md) · [GEPA 实验模板](../../configs/gepa.experiment.example.toml) · [RRSI 实验模板](../../configs/rrsi.experiment.example.toml)

## 登记、预检与运行

把 [平台配置模板](../../configs/platform.example.toml) 复制为 `configs/platform.toml`。其中的 `businesses`、`harness_repositories`、`benchmarks` 和 `workers` 分别登记服务、仓库、题包和模型。用 `defaults` 管理共享 Worker、预算、验收和采集设置。在业务槽位内引用登记的 Harness 仓库。 `token_env` 填环境变量名，密钥值在运行环境中设置。 [完整配置结构](architecture.md#统一配置入口设计)

```sh
cp configs/platform.example.toml configs/platform.toml
```

平台从项目根目录自动读取 `configs/platform.toml`。也可用全局 `rsi --config /path/platform.toml <子命令>` 或 `RSI_CONFIG` 指定文件。`state_dir` 相对统一配置，省略时使用该文件旁的 `.rsi/`。没有统一配置时，`rsi benchmark` 子命令读取 `RSI_BENCHMARK_REGISTRY` 指定的题包库。

`experiments/invoice-rules.toml` 是每轮实验准备的一份配置。把 ID 和版本换成实际登记值。下例继承默认反思模型和验收策略。

```toml
schema = "rsi.experiment.v1"
business = "invoice-staging@v1"
benchmark = "invoice-payable@v2"
optimizer = "gepa@v1"

[parameters]
reflection_minibatch_size = 3

[budget]
max_trials = 30
```

平台从业务能力回执确认实际 OpenCode 版本和制品摘要。默认以部署报告的活动 SHA 为基线，首次接入可在实验 TOML 增加 `[baseline]` 和 `tag = "v0"`，也可填完整 `commit`。每个业务登记一个仓库，与业务的各 Harness 槽位关联。需要并行维护时，用 Harness ID 划分发布线。

平台用算法版本、实际 Runtime 版本和 Git 基线推导可编辑范围。GEPA 默认接收全部通过兼容声明的基线资源。兼容声明允许创建的精确文件路径也会进入候选空间。单目标算法只有一个合格资源时直接使用，存在多个时在实验 TOML 顶层填 `target = "<资源 ID>"`。多目标算法用可省略的 `[[targets]]` 限定范围。`rsi preflight` 的 `selection` 列出本轮范围，同一范围写入实验锁。已有实验配置中的 `[[targets]]` 继续按原记录解析。

1. 已有受管基线时使用其 SHA 或 tag。首次用 `rsi git-seed seed.json ./native ./harness-checkout` 生成平铺基线，其中 `./native` 直接放 `AGENTS.md`、`.opencode/` 等原生文件。提交并推送到业务登记的仓库。 [Git 种子模板](reference/opencode-seed.json)
2. 用 `rsi benchmark import --ref invoice-payable@v2` 从统一配置选择题包来源。 [Benchmark 来源设置](#登记-benchmark)
3. 确认锁定的 Docker 镜像可用，执行 `rsi fetch-optimizer gepa@v1` 安装归档。路径默认是 `<state_dir>/optimizer-sources/gepa/v1.tar.gz`，也可在统一配置的 `optimizer_artifacts` 登记指定文件。
4. 执行 `rsi run experiments/invoice-rules.toml --run-id pilot-01`。也可先用 `rsi discover <实验.toml>` 查看资源，再用 `rsi preflight <实验.toml> --write-lock pilot.lock.json` 冻结输入，最后执行 `rsi run --lock pilot.lock.json --run-id pilot-01`。
5. 查看 `<state_dir>/runs/pilot-01/validation-report.json` 的逐题结果。通过后生成 `harness-bundle.json`。审核后执行 `rsi publish <state_dir>/runs/pilot-01 --version pilot-v1`，业务部署填写该正式 tag。

## 登记 Benchmark

在统一配置引用的题包 ID 下声明目录或版本化 HTTP 导出。

```toml
[benchmarks."invoice-payable@v2".source]
adapter = "directory@v1"
path = "../datasets/invoice-payable/v2"
```

目录相对于 `platform.toml` 解析。HTTP 来源用 `adapter = "http-export@v1"`、`base_url` 和可选 `token_env`。题包条目可填 `expected_package_digest`。只有冻结题包使用 HTTP 评分时，再增加同一题包的 `.grader`，填写 `adapter = "http@v1"`、`base_url` 和 `token_env`。导入一次后，实验按固定版本读取 `<state_dir>/benchmarks.sqlite3`。

```sh
rsi benchmark import --ref invoice-payable@v2
rsi benchmark show invoice-payable v2
```

录入外部 HTTP 评分器时，预检校验实际评分器摘要和业务证据能力。 [题包、HTTP 和评分契约](data-contracts.md#benchmark-快照与评分)

## 已移除的历史格式

当前版本只运行一条主路径：带 `schema = "rsi.experiment.v1"` 的实验 TOML、`platform.toml` 登记、`rsi.native-bundle.v2` 候选、`train` 与 `val` 两个分集。以下历史读法已从代码中移除。

| 已移除 | 现在的做法 |
| --- | --- |
| 不带 `schema` 的内联实验配置，以及 `RSI_CONFIG_ROOT` 目录式登记 | 把业务、Worker、Benchmark 和仓库登记写入 `platform.toml`，实验 TOML 只做引用。 |
| 单组件协议（Skill 正文、OpenCode 规则与 Agent Prompt、DSH Persona 与文本行）及其业务连接器 | 用 `rsi.native-bundle.v2` 和对应 Runtime 的原生映射登记同一资源。 |
| `search` / `sealed` 题包、`dev` 分集和 `rsi.benchmark-http.v1` | 以 `train` / `val` 重新导入题包，评分服务使用 `rsi.benchmark-http.v2`。 |
| `rsi.harness-bundle.v1` 验收包、`sealed-report.json` 和 `rsi publish <配置> <bundle>` | 验收包为 `rsi.harness-bundle.v2`，发布命令为 `rsi publish <运行目录> --version <版本>`。 |
| SkillOpt、SkillAdam 和 ACE 作者算法 | 无替代。 |
| `rsi.git-harness.v1` 清单及其按候选命名的实验分支 | 基线使用 `rsi.git-harness.v3` 精简清单，平台产生的实验和发布提交使用 `rsi.git-harness.v2`。 |
| DSH、Claude Code 以及 OpenCode `1.18.33`、`2.4.0`、`2.4.6` 的 Runtime 登记 | 平台只登记 OpenCode `1.18.31`、`1.18.32` 和 `2.5.1`。 |

需要回放或发布上述格式的历史候选时，使用产生它的平台版本。按 `businesses/<业务>/<harness>/` 目录布局存放的 `rsi.git-harness.v2` 基线和已导入的 `rsi.benchmark.v2` 题包仍可读取。平台代码变化后，尚未执行的预检锁需要重新生成。

## GEPA 0.1.4 的配置项

| 设置 | 作用 |
| --- | --- |
| `[budget].max_proposals` | 反思改写调用上限。GEPA 可以按训练小批次淘汰改写，进入完整验证的候选数由实际搜索决定。 |
| `[budget].max_trials` | 业务试跑总预算。平台从中预留基线与候选的验证预算，并给 GEPA 设置内部评估次数上限。 |
| `[parameters].reflection_minibatch_size` | 每次取多少道训练题做反思。 |
| `[parameters].seed` | GEPA 内部采样种子，业务模型的输出仍由其自身配置决定。 |
| `[parameters].timeout_seconds` | 优化进程的运行时限。 |
| `[budget].max_parallel_trials` | 同一批内最多同时执行的题目数。 |
| `[validation].repeats` | 每份规则对每道验证题的独立试跑次数，默认 `1`。每次执行计入 `max_trials`。验收阶段对基线和候选各自重新试跑，平台为此预留 `2 × val 题数 × repeats` 次试跑。 |
| `[validation].min_correct_delta` | 用于重复运行的二值验证。与基线相比，正确次数的差达到该阈值时才记提升或退步。GEPA 按相对得分选优，提升题数大于退步题数时通过验收。省略时使用逐题平均分。 |
| `[validation].trial_score_delta` | 用于重复运行的连续评分题包。将同一题两边的试跑得分分别排序，比较同一位置的比分。一次比分达到阈值才计方向，净改善或净退步次数达到过半才计为一道提升或退步。整组提升题数大于退步题数时通过。 |

搜索轮数由 GEPA 的停止条件和搜索结果共同决定。原版还支持候选选择策略、候选合并和反思成本预算。逐题重复评估由平台通过原版评估接口实现，训练题每次请求仍执行一次。在 `validation-report.json` 中，重复试跑记录在逐题的 `repetitions` 下，顶层请求 ID 和 Trace 摘要指向第一条。 [原版 GEPA 0.1.4 接口](https://github.com/gepa-ai/gepa/blob/ce5b0d6e3d6af6c6dbec6de2c54536bbb961d309/src/gepa/api.py)

例如二值任务可在 `[validation]` 设置 `repeats = 3` 和 `min_correct_delta = 2`。报告的 `validation_comparison` 记录两边答对次数、逐题的 `+1 / 0 / -1` 与通过状态。原始均分和每次试跑同时保留。

## Git 仓库与版本规则

```text
仓库根目录/
├── harness.json
├── AGENTS.md
└── .opencode/
    ├── skills/invoice-check/SKILL.md
    └── plugins/lookup/index.ts
```

业务仓库的 `rsi.git-harness.v3` 清单保存 `format`、`business_id`、`harness_id` 和 `runtime`，其中 `runtime` 声明 `family` 和精确 `version`。平台从固定 commit 读取原生文件，并生成候选协议所需的完整索引。例如 Git 根目录的 `AGENTS.md` 在执行协议中对应 `project/AGENTS.md`。

| Git 标识 | 用途 |
| --- | --- |
| `refs/heads/experiments/<业务>/<harness>/runs/<run>` | 一次实验在 `runs/<run-id>/harness.git` 里建一条本地分支，按评测顺序追加候选 commit。重复评测复用原 commit。本地候选清单保存算法和实验来源。 |
| `refs/heads/releases/<业务>/<harness>` | 一套 Harness 的正式版本线，每次批准的版本追加一个 commit。需要并行维护时新增 Harness ID 和分支。 |
| `refs/tags/harness/<业务>/<harness>/<版本>` | 固定发布版本。`rsi publish` 将发布分支和 tag 一起提交，重发相同版本复用原 tag。 |
| `refs/tags/harness-baselines/<业务>/<harness>/<SHA>` | 冻结基线未出现在正式分支历史时，随正式发布固定其 Git 引用。 |

实验分支的第一条候选 commit 以固定基线为父，后续候选以该分支的上一条 commit 为父。每份候选仍从冻结的基线独立校验，候选之间的优化谱系保存在实验账本。发布分支按正式版本顺序追加，保存胜出文件与来源实验 SHA，因此删除实验分支不影响已发布文件的加载。新基线、候选和发布使用根目录布局，已有 `businesses/<业务>/<harness>/files/` 布局和已发布 tag 可按历史 commit 继续读取。

在 `platform.toml` 的业务槽位引用 Git 仓库登记并填写 Harness ID。默认从业务的 `GET /v1/capabilities` 读取 `active_harness.git_commit`，从登记的 Git 仓库取回这个精确 commit，并核对它属于同一业务、harness 和 runtime。`rsi run` 启动时锁定 SHA，有效范围覆盖整个实验。`discover` 和 `preflight` 各自查询调用时的实际版本。发布及回放读取验收包中已经冻结的基线，即使业务后续升级或回滚也使用原实验版本。

首次接入尚无已激活版本时，在实验的 `[baseline]` 用 `tag` 或 `commit` 明确指定初始版本。自动模式下，业务未报完整 SHA 或仓库无法读取该版本时，平台会停止并报告错误。

`rsi publish` 核对原始 `validation-report.json` 及接受的实验 commit，把原生文件一致、带验收来历的版本追加到发布分支，并以一次原子 push 创建 tag。Git 写权限配置在平台。业务正式部署的启动进程需要读取发布 tag，业务实验 HTTP 服务只需平台请求的认证凭据。

用 `rsi replay experiments/invoice-rules.toml <state_dir>/runs/pilot-01/harness-bundle.json --git-commit <候选 SHA>` 回放已经落后于本地实验分支头的已验收候选。回滚正式版本时，业务将部署环境变量切换到旧 tag 并重启。平台验证使用旧版本对应的验收包执行 `rsi replay ... --git-ref refs/tags/harness/<业务>/<harness>/v1`，发布分支头保持最新版本。

### 实验和发布元数据

| 信息 | 精简格式的来源 |
| --- | --- |
| 原生文件清单 | 平台从选定 commit 的 Git tree 读取完整快照，继续校验文件类型、路径和大小，并保留业务引用的本地依赖。 |
| 组件和字段选择器 | 平台用对应 Runtime 的映射发现组件，再按算法兼容性和实验 `targets` 确定可编辑范围。实际范围写入实验锁，用于回放。 |
| 运行时制品摘要 | 在线实验从业务能力接口取得实际摘要。使用精简基线跑离线实验时，在 `platform.toml` 的业务槽位配置 `artifact_digest`（64 位小写十六进制 SHA-256）。平台把实际摘要写入实验锁。 |
| 基线、候选及实验来源 | 平台保存基线与候选的完整 SHA、算法、Benchmark 和实验来源，用于验收和回放。 |
| 正式发布验收 | 平台把正式发布记录写入发布 commit 的 `RSI-Release-Manifest`，发布 tag 指向这个 commit。业务接收器读取该记录，校验业务与 Harness 身份、运行时和验收状态。 |

已有 `rsi.git-harness.v2` 清单与历史 tag 继续按原格式读取。实验 HTTP 由平台生成完整的候选载荷和加载校验所需的元数据。部署使用旧接收器时，先升级接收器再切换到精简格式的发布 tag。

## 正式业务加载

业务部署在进程环境中填仓库地址和发布版本号。下面是 OpenCode 业务的启动配置示意，业务实际启动命令沿用自己的部署方式。

```sh
export BUSINESS_RSI_HARNESS_ID=invoice
export BUSINESS_RSI_REPOSITORY="$HARNESS_REPOSITORY"
export BUSINESS_RSI_HARNESS_VERSION=pilot-v1
export BUSINESS_RSI_STATE_DIR=/var/lib/invoice-service/harness
```

接收模块取 `refs/tags/harness/<业务>/<harness>/<版本>`，校验发布来历、业务身份、Runtime 制品和文件索引，再将文件与清单写入本地版本目录。服务在开始接单前固定 SHA，OpenCode 通过原生入口使用该目录。标签找不到、身份或文件检查失败时，启动失败。实验接单仍从请求中恢复候选到独立的临时目录。

升级和回滚都通过更新 `BUSINESS_RSI_HARNESS_VERSION` 后重启实现。回滚不推进或重写 Git 发布分支。业务上线前可以保有现有部署方式作为首版回退选项。`v0` 是初始实验基线，业务正式入口接受已通过验收的发布 tag。 [Python 启动加载](../../backend/rsi_platform/receiver/release.py)

## 运行目录与归档

```text
<state_dir>/runs/<run-id>/
├── experiment.toml 和 experiment.lock.json
├── harness.git
├── state.json、ledger.sqlite3 和 artifact-index.json
├── traces/<trace-digest>.json
├── artifacts/<sha256>
├── grades/<request-id>/
├── optimizer/
├── validation-report.json
└── harness-bundle.json
```

每次运行都有独立目录。验证报告的 `request_id` 可以在账本和索引中找到对应 Trace、评分及附件。`harness-bundle.json` 在验收通过后生成。启用 `[capture].optimizer_debug = true` 可以保留反思与批次反馈。

### 版本记录

带 Benchmark 的实验在预检和开跑时读取 `GET /v1/capabilities`。`rsi run` 在执行候选前把已解析的版本和配置写入 `experiment.lock.json`。

| 来源 | 记录项 | 锁内位置 |
| --- | --- | --- |
| 业务端 | 业务代码 | `business.versions.code_commit` |
| 业务端 | 当前 Harness 组件 | `business.active_harness_commit`。`harness.git.baseline_commit` 另存本轮使用的基线。 |
| 业务端 | 业务数据 | `business.versions.data_version` |
| 业务端 | 业务模型 | `business.versions.model` |
| 业务端 | OpenCode | `harness.runtime_lock` 的精确版本和制品摘要 |
| 平台 | Benchmark | `benchmark.snapshot`，含题包、分集与评分定义的摘要 |
| 平台 | 进化算法 | `optimizer.ref` 和 `optimizer.author.commit` |
| 平台 | 进化模型 | `optimizer.worker`，含模型 ID 和可配置的 `model_version`。测试模型记录 fixture 摘要。 |
| 平台 | Trace | `business.trace_format` 和 `business.protocol`，输入证据快照记录在 `evidence` |
| 平台 | RSI Platform | `execution.platform_build`，包含平台代码和随包 TOML 的指纹 |
| 平台 | 实验配置 | `targets`、`optimizer.parameters` 和 `execution`，含预算、验收条件与 `execution.effective_config_digest` |

业务接收器可以省略 `business_versions`，此时实验锁只记录业务已报告的版本。基于已归档证据的实验从 Git 基线和证据快照解析输入。回放会核对原实验记录过的业务代码、数据和模型版本。 [能力与回执协议](data-contracts.md#标准业务-http)

依赖代码和运行事实改变后，为新实验重新生成预检锁。已经运行完的实验用自己的锁、验收包和候选库回放或发布。

### 报错怎么读

CLI 把错误写到标准错误并以非零状态退出。配置、登记、题包和业务回执不符合要求时，报错直接说明哪个字段或哪个文件。报错以 `malformed input or internal error` 开头时，说明某份文档的结构出乎意料，或平台自身有缺陷。设置 `RSI_DEBUG=1` 重跑可以看到完整的调用栈，用来区分这两种情况。

运行目录的 `state.json` 在失败时记录错误类别：`business_run_failed` 是业务任务失败，`benchmark_grading_failed` 是评分服务失败或不可用，`activation_rejected` 是候选、回执或 Git 引用未通过核对，`infrastructure_error` 是其余的网络、Git 和沙箱故障。优化器沙箱自身出错时报 `Optimizer sandbox failed` 并指向 `optimizer/author.stderr.log`；试跑或评分出错时保留各自原本的报错。

## 复跑与验收

- 用真实 OpenCode 和确定性模型跑发票核算任务，验证原版算法试跑、评分、本地候选和手动发布。 [原版算法复验](../../tests/e2e/author_invoice.py)
- 现有 `harnesslens-business-demo` 可用下面的命令验证统一配置。 [联调脚本](../../tests/e2e/opencode_startup.py)
- HTTP 题包来源和原评分器可以独立复验。验收覆盖分集快照、逐题证据和评分身份。 [外部 Benchmark 参考服务](../../tests/e2e/external_benchmarks/)

```sh
uv run python tests/e2e/opencode_startup.py \
  --demo ../harnesslens-business-demo \
  --opencode-config ../harnesslens-business-demo/business/opencode.toml \
  --source /path/to/gepa-v1.tar.gz \
  --output runs/invoice-unified
```

脚本在指定的全新目录生成 `platform.toml`、唯一一份 `experiment.toml` 和独立的本地 Git 仓库。从 demo 原题单导入 6 道训练题和 3 道验证题。两轮 GEPA 都从初始 `v0` 运行，使用本地 HTTP 反思模型产生两个可区分的候选。通过验收后分别发布 `v1`、`v2`，并以业务正式入口验证 `v1 → v2 → v1`。`result.json` 记录验证分数、发布 SHA、业务实际加载的文件树摘要和按 SHA 回放结果。


## FDA 与 NMC 固定题包

从 [研究业务配置](../../configs/research.platform.example.toml) 登记题包。FDA 使用 `fdabench-report@lite-rs-train40-val20-s42`（40 train、20 val，HTTP 评分）。NMC 使用 `nmc-claims-retrieval@train35-val15-json2-339f1b02e2c5`（35 train、15 val，`json_fields`）。配置锁定包摘要，导入命令会核对实际目录内容。

```sh
rsi --config configs/platform.toml benchmark import --ref fdabench-report@lite-rs-train40-val20-s42
rsi --config configs/platform.toml benchmark import --ref nmc-claims-retrieval@train35-val15-json2-339f1b02e2c5
```

两套题包都可以在实验 TOML 选择 `gepa@v1` 或 `rrsi@v1`。FDA 参考接收器使用 `1.18.32`，接受 `AGENTS.md` 和 `fda-report` Skill 的内容替换。NMC 五目标参考接收器使用 `1.18.31`、部署修订 `nmc.v3`。沿用 FDA 原验收时在 `[validation]` 填 `repeats = 3` 和 `trial_score_delta = 0.125`。沿用 NMC 原验收时填 `repeats = 3` 和 `min_correct_delta = 2`。

在同一业务切换 OpenCode 版本时，用目标制品实现业务接收端的启动与 Trace 采集，再为该版本建立 Git 基线和槽位。V1 的 `agent.<id>.prompt` 在 2.5.1 的原生基线中对应 `agents.<id>.system`。预检按业务实际回执核对 Runtime 和 Git 基线。

## RRSI v1

`rrsi@v1` 和 `gepa@v1` 都准入 OpenCode 1.18.31、1.18.32、2.5.1，按版本的兼容清单开放组件。使用同一个业务 HTTP Bundle、Git 基线和 Benchmark 登记，每个实验显式选择算法。首次启用时，按 [RRSI worker Dockerfile](../../deploy/optimizer-worker/rrsi.Dockerfile) 构建本地隔离镜像并读取内容 ID。

```bash
docker build -f deploy/optimizer-worker/rrsi.Dockerfile -t rsi-rrsi-worker:v1 deploy/optimizer-worker
docker image inspect rsi-rrsi-worker:v1 --format '{{.Id}}'
```

把镜像 ID 和源码归档地址登记到 `platform.toml` 的 `[optimizer_artifacts."rrsi@v1"]` 里。`rsi fetch-optimizer rrsi@v1` 根据版本清单下载并验证源码，也可把已校验归档放到登记路径。见 [平台配置示例](../../configs/platform.example.toml) 和 [RRSI 实验示例](../../configs/rrsi.experiment.example.toml)。

未填写 `[[targets]]` 时，RRSI 从基线清单纳入所有兼容的已有资源，包括兼容版本已登记的工具、Hook 和步数字段。填写 `[[targets]]` 可以用 `replace_native_resource` 限定已有资源，用 `create_native_file` 预留新 Skill、子 Agent、工具或 Hook 的精确路径，用 `delete_native_file` 允许运行中剪枝已登记的资源。后者也允许更新该资源。Agent 步数遵循 OpenCode 的正整数约束，可通过目标的 `choices` 限定。每轮可同时修改多个组件。应选有对应加载证据的业务接收器，发票演示的单规则接收服务仅适用于规则实验。

`T` 为轮数，`m` 为每轮候选数，`k` 为每题试跑次数，`b_min` / `b_max` 为单候选机制数预算。默认用基线的重复试跑估计 `delta`，也可显式指定。目标 Agent 必须报告每次执行的真实 token 用量。预检预留基线、各轮最坏候选试跑及最终验证。RRSI 只读取 `train`，平台用 `val` 独立验收，支持沿用实验的多次验证设置。运行目录中 `optimizer/native/frontier.json` 和 `optimizer/native/edit-history.jsonl` 保存原版选优状态与编辑历史。
