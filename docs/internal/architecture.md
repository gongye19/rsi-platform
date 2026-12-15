# RSI Platform 架构与扩展

运行者是后端工程师。平台从版本化 Benchmark 取公开任务，把本轮 Harness 候选经 HTTP 交给业务 Agent 的完整入口，取得业务结果、实际加载回执和 Trace。作者算法在 Docker 中请求候选试跑，平台负责评分、验收和归档。后端审核已验收的候选，再手动推送正式版本。 [交互架构图](architecture.html)

```mermaid
flowchart LR
    CLI[CLI 与实验 TOML] --> App[实验编排、评分及验收]
    Bench[版本化 Benchmark] --> App
    Git[(远端 Harness 仓库)] -->|固定基线 SHA| App
    App <-->|候选与评测回调| Worker[原版算法 Docker 进程]
    App -->|公开任务与候选 Bundle| Biz[完整业务 Agent]
    Biz -->|结果、加载回执和 Trace| App
    App --> Runs[(本地实验目录)]
    Runs -->|审核通过后手动发布| Git
    Git -->|按发布 tag 同步| Prod[业务正式部署]
```

## 项目目录

```text
rsi-platform/
├── backend/rsi_platform/
│   ├── cli.py                       # rsi 命令入口
│   ├── application/                 # 怎么跑平台用例
│   │   ├── bootstrap/               # 读取登记、查询业务能力、装配依赖
│   │   ├── experiments/             # 预检锁、候选试跑、验收、回放
│   │   └── releases/                # 验收包、发布和原生文件导出
│   ├── integrations/                # 四类外部接入，各自维护规则和版本
│   │   ├── businesses/
│   │   │   ├── connectors/          # 调完整业务入口
│   │   │   └── trace/               # 归一化回执、事件和附件
│   │   ├── benchmarks/
│   │   │   ├── sources/             # 从目录或 HTTP 取得题包
│   │   │   └── graders/             # 规则评分和 HTTP 评分桥接
│   │   ├── harnesses/
│   │   │   ├── runtimes/            # 家族、精确版本、原生位置、加载证据
│   │   │   └── legacy/              # 历史单组件协议和旧算法档位的回放类型
│   │   └── optimizers/
│   │       ├── plugins/             # 每个作者算法的版本、兼容记录和实现
│   │       └── shared/              # 共享的沙箱回调和 Skill 处理
│   ├── infrastructure/             # Git、SQLite、文件、HTTP 和 Docker 实现
│   ├── protocols/                  # 共享身份、摘要、Trace 等数据契约
│   └── receiver/                   # 可供业务独立引用的接收与正式加载入口
├── configs/                         # 统一平台配置和模板
├── docs/
│   ├── external/                    # 可独立转发的接入规范
│   └── internal/                    # 架构、运行手册、数据契约与必要样例
├── examples/                       # 参考业务与样例数据
├── tests/                           # 架构、契约、集成和端到端复跑
├── deploy/optimizer-worker/         # 作者算法依赖镜像
└── console/                         # 独立的 TypeScript 界面原型
```

`backend/` 是 Python 源码根，`rsi_platform` 是安装包名。`application/` 编排一次运行，`integrations/` 定义每一方的接法，`infrastructure/` 提供可替换的 I/O 实现。`receiver/` 只使用共享契约、Harness 解包与 Git 读取，可在业务侧独立导入。 [目录依赖检查](../../tests/architecture/test_package_boundaries.py)

## 四类接入怎么对应

| 接入 | 版本和匹配 | 新增时改哪里 |
| --- | --- | --- |
| **业务 Agent** | `business = "<id>@<version>"` 选择某套部署登记。业务报告实际部署、Runtime、制品摘要、活动 SHA 和可提供的 Trace 格式。一个业务可登记多个 Harness 槽位。 | 标准 HTTP 在 `configs/platform.toml` 的 `[businesses]` 中登记。新协议在 `integrations/businesses/connectors/` 实现 `BusinessEndpoint`，加入 `registry.py`，在 `trace/` 转换证据。 |
| **Harness Runtime** | 精确到 `opencode@1.18.31` 一类的家族与版本。版本引用共享的原生映射，映射写清文件、字段选择器和加载证据。平台按版本给出组件能力，再根据 Git 基线列出具体资源。 | 在 `integrations/harnesses/runtimes/<family>/releases/` 登记版本，原生坐标或加载语义变化时增加同家族的 `mappings/`。 |
| **Benchmark** | `benchmark = "<id>@<version>"` 选择冻结题包。分集、公开题目、私有评分资料、输入输出 Schema 和评分器摘要共同标识这版题包。 | 新数据直接导入。新读取渠道在 `integrations/benchmarks/sources/` 接入，新增评分方式在 `graders/` 实现并验证算法可见性。 |
| **作者算法** | `optimizer = "<id>@<version>"` 选择平台适配版本。该版本独立锁定作者提交、源码归档、镜像、编辑能力、Benchmark 可见性和 Trace 选择。 | 在 `integrations/optimizers/plugins/<id>/` 增加版本清单、`host.py`、`guest.py`，需要按组件提取证据时实现 `trace.py`。 |

算法的上游版本、源码 SHA 与平台适配版本分别记录。相同上游提交可以有多个适配版本。不兼容的实现通过清单的 `implementation` 选择 `implementations/<实现名>/`。原生编辑许可放在 `compatibility/<算法适配版本>/<runtime>/<精确版本>.toml`，匹配组件、路径、选择器和操作。运行前用 `rsi discover` 看基线资源，用 `rsi preflight` 查实际准入。 [配置和命令](runbook.md)

平台的七组能力用于描述不同 Runtime 的共性。OpenCode 1.18.31 的上游盘点有 22 项，原生 Bundle 映射有 16 个历史组件 ID，算法匹配使用原生坐标和实际验收规则。三个受支持的 OpenCode 1.18 补丁版本共享映射，各自固定源码、制品和运行回执。跨版本试跑时为目标版本登记基线。 [OpenCode 源码盘点](../../backend/rsi_platform/integrations/harnesses/runtimes/opencode/audits/1.18.31.toml) · [原生映射](../../backend/rsi_platform/integrations/harnesses/runtimes/opencode/mappings/v1.toml)

## 首次接入和仓库登记

对外接入涉及业务 API、Benchmark 和一套可加载的 Harness 基线。Runtime 目录与算法适配由平台维护，业务侧继续运行自己的完整 Agent。业务 API 提供实际运行身份和加载证据，平台从中匹配 Runtime 和组件。Harness 仓库提供业务自己的文件及版本。三个对象的接口职责和版本可以分别维护。Python 项目可复用 `rsi_platform.receiver` 校验和解包候选，业务负责把它装配进完整任务入口。

| 已有条件 | 接入工作 |
| --- | --- |
| 标准业务 HTTP、可按请求加载候选、可返回生效证据 | 复用 `http@v1`，填写服务地址和凭据引用。使用已有基线联调一条完整任务。 |
| 业务已有自定义 API，候选能实际加载 | 业务交付请求、响应与 Trace 样例，平台按来源编写连接器。统一之后，Benchmark 和算法沿用各自的适配。 |
| 业务运行只支持启动时加载固定 Harness | 业务侧需提供实验入口，为每个请求加载候选并记录绑定该次运行的证据。仅有问答接口时无法比较 Harness 改动。 |
| 固定答案或可确定评分的题包 | 提供 `train`、`val` 和参考数据，目录或标准 HTTP 导入后可运行。只有开放题 Rubric 时，需要先配置并校准实际评分器。 |

独立仓库登记在 `platform.toml` 的 `[harness_repositories]`，业务槽位用 `harness_repository` 和 `harness_id` 关联。实验锁记住仓库 URL、归属和基线 SHA，`rsi publish` 从锁读取发布目的地。 [Harness 仓库规范](../external/harness-repository-handoff.md) · [配置与命令](runbook.md#登记预检与运行)

## 统一配置入口设计

运行平台所需的外部依赖集中在 `configs/platform.toml`。每套平台部署使用自己的配置文件，后端可以从中找到所有业务、仓库、题包来源与评分、反思模型，以及共享运行默认值。每一轮另写一份简短的实验 TOML。

### 各项配置归属

| 位置 | 内容 | 改动时机 |
| --- | --- | --- |
| 平台代码与随包清单 | 业务协议和实现、支持的 Runtime 版本与组件映射、算法源码与兼容的镜像、可写操作、评分方法和合法取值、算法自己的参数默认值 | 增加平台能力或发布新适配版本 |
| `configs/platform.toml` | 业务服务地址与部署登记、Harness 仓库与命名空间、Benchmark 导入来源和评分连接、反思模型档位、默认试跑预算和运行存储位置 | 接入新服务、调整部署或修改通用默认值 |
| `experiments/<name>.toml` | 本轮选用的业务、Benchmark 和算法。可按需指定槽位、反思模型、基线、预算、算法参数、验收和采集。单目标算法有多个合格资源时指定 `target`。 | 跑新实验或做对照 |
| 平台进程环境 | `RSI_CONFIG` 指向统一配置，HTTP 调用所需的令牌由配置中的 `token_env` 引用，Git 凭据通过运行主机的 SSH 或凭据配置提供 | 部署平台或轮换凭据 |
| 业务部署环境 | 正式启动加载的 Harness 仓库和发布 tag，由业务服务持有并报告活动 SHA | 发布后升级或回滚业务 |
| 平台自动生成的实验锁 | 从配置和实时回执解析出的业务部署、精确 Runtime、模型身份、Benchmark 摘要、仓库、基线 SHA、预算与验收条件 | 每次预检或运行时生成 |

URL、模型名、预算和默认验收不从环境变量覆盖。环境变量提供入口路径和授权材料，实际 Runtime 版本和活动 SHA 由业务回执确认。登记的 `expected_runtime` 是断言，业务回执不同则预检报错。题目正文、参考答案、原生文件和 SQLite 数据继续存放在各自的归档或仓库中，统一配置只保存来源和引用。

作者源码归档的预期摘要由算法清单规定，下载后的文件留在平台存储目录。运行主机需要单独提供制品时，可在统一配置的 `[optimizer_artifacts."<id>@<version>"]` 中登记归档位置 `source_archive`。插件没有锁定镜像时，可在同一处填 `sandbox_image`，使用内容摘要。实验锁记录实际使用的归档摘要和镜像摘要，文件摆放位置属于运行环境。

### 统一配置与实验示例

```toml
schema = "rsi.platform-config.v1"

[storage]
state_dir = "../.rsi"

[defaults]
worker = "reflection@v1"

[defaults.budget]
max_trials = 40
max_proposals = 4

[defaults.validation]
repeats = 1

[businesses."invoice-staging@v1"]
agent_id = "invoice-service"
deployment_revision = "invoice.v1"
default_slot = "invoice"

[businesses."invoice-staging@v1".connection]
adapter = "http@v1"
base_url = "https://invoice-staging.example.invalid"
token_env = "RSI_INVOICE_TOKEN"

[businesses."invoice-staging@v1".slots.invoice]
harness_repository = "invoice-harness@v1"
harness_id = "invoice"
expected_runtime = "opencode@1.18.32"

[harness_repositories."invoice-harness@v1"]
repository = "git@github.com:example/invoice-harness.git"
allowed_namespaces = ["invoice-service/invoice"]

[benchmarks."invoice-payable@v2".source]
adapter = "directory@v1"
path = "../datasets/invoice-payable/v2"

[workers."reflection@v1"]
mode = "chat-completions"
url = "https://models.example.invalid/v1"
model = "reflection-model"
token_env = "RSI_REFLECTION_TOKEN"
```

HTTP 题包来源和评分连接分别在同一个 Benchmark 的 `.source`、`.grader` 表登记。首次导入后，实验读取已登记的快照。题目或评分语义变化时发布新题包版本。仅变更导入地址时可用 `expected_package_digest` 核对同一快照。业务部署、仓库地址或反思模型身份变更时使用对应登记的新版本。

实验只填写本轮选择或需要覆盖的字段。此例继承共享反思模型和验收默认值，只覆盖本轮试跑预算。

```toml
schema = "rsi.experiment.v1"
business = "invoice-staging@v1"
benchmark = "invoice-payable@v2"
optimizer = "gepa@v1"

[budget]
max_trials = 30
```

### 入口、优先级和锁

1. 统一配置寻找顺序为显式 `rsi --config <路径>`、`RSI_CONFIG`、当前目录下 `configs/platform.toml`。按预检锁运行或回放时，在显式参数和 `RSI_CONFIG` 之后使用原锁记录的配置路径。只设置旧的 `RSI_CONFIG_ROOT` 时沿用旧目录读法，优先于隐式发现。确定入口后只读该文件。相对路径按声明所在文件解析。显式指定的文件不可用时直接报错。
2. **只有声明可按轮调整的字段才应用覆盖。** 预算、验收及采集开关按字段解析，优先级为本轮实验值、统一配置共享默认、平台默认。算法参数用本轮显式值或算法版本默认。业务 URL、仓库目的地、评分器和模型端点来自被引用的登记。每轮需要换服务或模型时换登记引用。来源地址和版本不经任意环境变量注入。
3. **依赖按引用解析并校验。** 从业务槽位取仓库，从业务回执取实际 Runtime。基线优先使用本轮显式 tag 或 SHA，省略时取业务实际活动 SHA。写入实验锁时全部落实到精确 SHA。仓库命名空间、实际部署、Runtime 制品、组件和算法准入均在预检核对。
4. **锁计算使用本轮实际引用的登记及生效值。** 业务摘要覆盖公共连接字段和选中的槽位。Benchmark 运行锁覆盖冻结快照和实际评分连接，导入地址随统一配置管理。新增无关业务、修改其他槽位或改动未使用的默认值不影响旧锁。模型 ID、评分口径、基线选择或生效阈值变化须重新预检。锁可以保存凭据引用，密钥值、授权头和私有参考答案留在各自的存储边界。常规凭据轮换不改变锁，改变业务租户或身份时登记新版本。运行目录和缓存路径不参与实验身份的比较。
5. **发布沿原实验锁执行。** 统一配置修改或仓库迁移后，已验收候选仍按原锁的仓库地址和命名空间发布。业务正式启动独立选择发布 tag。重新生成实验锁的操作由实验操作者显式发起。

用 `rsi benchmark import --ref invoice-payable@v2` 导入题包，`rsi preflight experiments/invoice-rules.toml --write-lock pilot.lock.json` 复核组合，或直接运行 `rsi run experiments/invoice-rules.toml`。统一入口缺少登记时直接报错。旧配置文件和已完成实验的回放仍支持旧目录读法。切换入口时重新生成尚未执行的预检锁。 [迁移步骤](runbook.md#从旧目录迁移)

## 算法与 Harness 版本组合

表中列的是已准入的精确组合。新增组合须用真实 Runtime 核对加载证据，再更新兼容记录。历史回放版本可用 `rsi catalog` 查询。 [算法插件目录](../../backend/rsi_platform/integrations/optimizers/plugins/) · [原生联调脚本](../../tests/e2e/author_invoice.py)

| Harness | GEPA | SkillOpt / SkillAdam | 离线 ACE |
| --- | --- | --- | --- |
| OpenCode 1.18.31 | `AGENTS.md` 正文、JSON 命名 Agent Prompt、Skill 正文 | Skill 正文 | — |
| OpenCode 1.18.32 | `AGENTS.md` 正文、JSON 命名 Agent Prompt、Skill 正文 | Skill 正文 | `AGENTS.md` 内的 Playbook |
| OpenCode 1.18.33 | `AGENTS.md` 正文 | — | — |
| DSH 0.2.3-alpha.4 | Persona 前缀、Skill 正文 | Skill 正文 | Persona 前缀内的 Playbook |
| Claude Code 2.1.334 | `CLAUDE.md` 创建及替换、附加系统 Prompt、Skill 正文 | Skill 正文 | `CLAUDE.md` 内的 Playbook |

GEPA 的搜索空间包含基线清单中该版本组合支持的全部资源，以及兼容清单允许创建的精确文件路径。算法在搜索过程中决定改动哪些组件。SkillOpt 和 SkillAdam 各使用一份已有 Skill 正文，SkillAdam 要求反思模型支持 tool calls。离线 ACE 使用一份初始化的 Markdown Playbook，当前支持 `text_exact` 并独立处理训练参考。单目标算法有多个合格资源时，实验配置用 `target` 指定 ID。四个插件调用作者原版代码，业务、Git 和反思模型凭据由宿主管理。 [算法数据可见性](data-contracts.md#原版算法能读取什么)

## 锁、候选和运行证据

运行输入由一个实验 TOML 选择。预检和运行使用同一匹配器，核对真实业务事实、原生组件、Benchmark、算法权限和预算。实验锁保存四方身份、实际基线 SHA、候选编辑计划、作者源码及镜像、预算和验收条件，并以 `lock_digest` 标识。部署或构建变化后重新预检。运行目录通过 `run_id` 区分同一配置发起的多轮实验。

试跑候选追加到本轮 `harness.git`。平台按候选 SHA 取原生文件，业务加载完回传回执。一次执行用 `request_id` 贯穿结果、Trace、附件和评分，账本用 `candidate_id` 加上本地 Git SHA 关联同轮候选。验收成功生成 `harness-bundle.json`。手动发布以一次原子 Git 更新写正式分支、固定 tag 及必要的独立基线引用。清单记录源基线、算法、Benchmark、验收摘要和本地候选 SHA。 [运行目录与发布命令](runbook.md)

沙箱内的临时文件按原算法方式就地读写。平台默认持久化评测和追溯所需的证据。需要作者原始中间产物时，在插件清单中声明允许的导出，再由单次实验启用。`optimizer/` 可保存选优记录、反思记录和启用的原生输出。检查点恢复需由对应算法适配实现。
