# 架构

## 0. 实验约束

整套系统建立在一个前提上：**除了 harness，什么都不许变。**

固定不变的有：模型、provider、reasoning level、任务侧工具、权限、预算、评测方式、
TRAIN/TEST split。可变的只有 harness 自身的可编辑通道——system prompt、
project instructions、工具描述、MCP 工具 schema、skills、agent 定义、hooks、
运行时 config。

因此任何分数变化都只能归因到 harness。这也是所有模块 prompt 里反复强调"不要
推断 grader 逻辑 / 隐藏答案 / reward 成因"的原因：一旦候选 harness 里出现了对具体
任务的记忆，改进就不再是 harness 层面的改进，而是泄题。

---

## 1. 控制器

`harnesslens/evolution/controller.py` 的 `IterationController` 按固定顺序驱动五个模块，
每步写 checkpoint 到 `runs/train/<run-id>/controller_state.json`。

```
ensure_baseline_event      基线 rollout（或复用已有 baseline event）
  └ checkpoint: baseline_ready
DiscoveryModule
  └ checkpoint: discovery_complete
ExperienceModule.run_baseline
  └ checkpoint: experience_complete
AnalyzerModule
  └ checkpoint: analyzer_complete
DiagnosticModule          有界复查尚未形成候选的 TRAIN 疑点
  └ checkpoint: diagnosis_complete
MainAgentModule  ──┐
  ├ channel preflight
  ├ 配对 screen rollout
  ├ 配对 confirm rollout（视 evaluation_mode 而定）
  ├ 兄弟候选挑战当前胜出版（需要时使用独立采样）
  └ 晋升判定 → 循环，直到预算耗尽或无可迭代候选
submission/final.json + CURRENT_HEAD.txt
```

### workflow fingerprint

run 开始时，`core/workflow_fingerprint.py` 会对 `run_e2e.py` 加 `harnesslens/**/*.py`
做整体 SHA256，写入 `runs/train/<run-id>/workflow_fingerprint.json`。此后每个
阶段边界都会重新校验。**run 进行中改动源码会直接让这次 run 失败**，必须换新
run-id——这是为了保证一次 run 的产物出自同一份代码。

同理，`evolution/baseline.py` 里的 `BASELINE_RUNTIME_FILES` / `BenchmarkConfig.runtime_files()`
按 cell 列出参与 rollout 的运行时文件，baseline event 记录它们的指纹；指纹不匹配
的 baseline 不能复用。

---

## 2. 五个模块

### Discovery（`evolution/discovery.py`）

两个探索角色，各自独立：

- **Task Explorer**：只看 TRAIN 任务定义，按用户目标分类，最多十个主类。不推断
  期望动作、grader 逻辑、隐藏答案。产出是后续归因的组织框架，不是结论。
- **Harness Query**：拿 architecture probe（真实启动一次目标运行时抓到的行为）、
  官方文档快照（`assets/docs_cache/`）、运行时观测、候选工作区契约，判定
  **这个 harness 在这个实验里究竟能改什么**。

Harness Query 的判定标准很严：一个通道算"当前可改"，必须同时满足——候选能用
`home/` 或 `project/` 下的文件实现这个机制、固定的运行时确实会加载它、有证据支持。
文档里写了但被固定配置覆盖、只能靠 CLI 开关、或者功能本身被禁用的，都算
conditional 或 unavailable，不算可改。

各 harness 的适配器在 `harnesses/harness_query_adapters.py`（codex / pi 的静态
native 适配器）与 `harnesses/opencode_harness.py`（opencode）。

### Experience（`evolution/experience.py`）

读全部 TRAIN 轨迹，产出两类自然语言段落：

- `reusable`：以成功为主的行为。保留具体上下文、动作顺序、工具与参数细节、
  观察到的结果、确认与分支逻辑。只有明确等价的路径才合并；成功分支有实质差异
  时保留为不同段落。**不允许把具体流程抽象成空泛原则。**
- `needs_adjustment`：反复出现的具体失败。只有当"可观察触发条件"与"问题行为"
  都匹配时才合并失败。单条失败轨迹只是一个有界观察，不构成 reward 成因；当同一
  任务的所有对比 trial 都失败时，该模式标为 unresolved，只陈述现象不下结论。

`scripts/stages/run_experience_comparison.py` 对应的比较模式则用于候选 vs 现任的差异分析。

### Analyzer（`evolution/analyzer.py`）

把 Experience 的段落归因到**能承载它的最窄通道**，产出带排序的候选组合。核心
判据是通道语义：可见时机、作用范围、约束强度、触发机制、回归风险。

- 选工具的提示 → 该工具的描述
- 选参数的约束 → 该参数的描述
- 有分支、参数、检查、恢复逻辑的有序流程 → on-demand skill
- 简洁的普适策略 → instructions
- 功能启用 → config

每个候选只承载**一个原子行为假设**，一个可观察触发条件、一个可观察结果。它可以
同时动多个通道，但前提是这些改动共同实现同一个假设；相互独立的流程必须拆成不同
候选。

`REUSABLE_*` 与 `ADJUSTMENT_*` 两套 prompt 分别处理两类经验，`POST_*` 版本用于
一次 rollout 之后的复盘归因。

### Main Agent（`evolution/main_agent.py`）+ Harness Editor（`evolution/harness_editor.py`）

Main Agent 负责选候选、排预算、决定评测模式、读 review 结果决定下一步
（accept / revise / replan / defer）。

Harness Editor 是真正动手改的角色：拿 Harness Query 报告，直接编辑隔离的
`home/` 与 `project/` 树。约束写在 `EDITOR_SYSTEM_PROMPT` 里，最关键的一条是
**候选产物里不得出现经验 ID、任务 ID、基准实体、字面答案或逐例映射**——学到的
东西必须表达成可复用的原则。

各 harness 的 `home/` 作用域：

| harness | home 作用域 |
| --- | --- |
| opencode | `XDG_CONFIG_HOME/opencode` |
| pi | `PI_CODING_AGENT_DIR` |
| codex | `CODEX_HOME` |

### Channel Preflight（`harnesses/channel_preflight.py`）

落地之后、花钱跑 rollout 之前，先花 1 个 creation 跑一次 preflight：验证被改的
每个通道**确实被运行时加载了**。改了 skill 但运行时没启用 skill 工具、改了
config 但被固定覆盖顶掉——这些在 preflight 就会被拦下，而不是浪费一整轮
rollout 才发现。失败会以 `ChannelPreflightError` 终止本候选并记录报告。

### Rollout（`evolution/rollout.py` / `evaluation/rollout_bridge.py`）

配对 rollout：候选与现任冠军在**同一批任务、同一 seed、同一 trial 数**下跑，
逐任务配对比较。`rollout_bridge.py` 负责与各基准的实际执行器对接，并保留每个
trial 的完整轨迹与 API trace（`validate_rollout_interactions` 会拒收缺少完整
trace 的记录）。

---

## 3. 晋升协议

```
screen  → 低成本初筛，至少 MIN_STANDARD_ROLLOUT_TASKS = 5 个任务
   │
   ├─ decision = accept_delta 且 evaluation_mode 需要复验
   │     └→ confirm：另一批任务上的独立第二次配对
   │           └→ 两次都赢 → 晋升，写入 CURRENT_HEAD.txt
   │           └→ 否则     → reject_unconfirmed_candidate
   │
   ├─ evaluation_mode = residual_probe 且 accept_delta
   │     └→ defer_residual_candidate（证据不足以支撑完整复验，挂起）
   │
   └─ 其它 → revise / replan，回到 Main Agent
```

三种 `evaluation_mode`：

| 模式 | 含义 |
| --- | --- |
| `standard` | 常规：screen + confirm |
| `terminal_screen` | 预算只够 screen，不做 confirm（此时不允许晋升） |
| `residual_probe` | 任务数低于常规下限（≥ `MIN_RESIDUAL_ROLLOUT_TASKS = 2`）的探针 |

关键不变量，都由 `controller.py` 里的断言强制：

- `assert_candidate_extends_champion` 校验候选实际继承本批提案的固定父版。
- `assert_confirmed_promotion`：没有 confirm 通过就不能晋升。
- 默认 `independent` 模式按顺序验证同一初始分析批次的兄弟候选。候选先通过相对提案父版的
  初筛和独立确认，已有不同胜出版时，还需在新采样上与该版本配对比较。最终提交沿真实谱系
  记录组件，兄弟版本各自的修改分别保存。
- `cumulative` 模式保留 `advance_cumulative_version` 对应的逐轮累加行为。

`HAI_CONFIRMATION_MODE=off` 可以关掉 confirm，但那样跑出来的结果只能当探索，
不能当结论。

### 算法变更记录 · 2026-11-30

原始源码版本为 `84b1cdd66bb94d71487fcfb3b13aa0ec4aef03a0`。本次变更记录在
`Constrain and verify evolution candidate behavior` 提交。

- Analyzer 为新候选指定触发条件、相近的排除场景，以及排除场景里应保留的动作。
- Editor 对照这些边界落地修改。控制器检查实际变更是否超出提案声明的通道。
- 初筛和复核用现有的配对 TRAIN 轨迹核对目标及保护动作。明确的工具调用可以直接从
  轨迹提取，证据不完整时记为未知。分析角色结合可见结果判断语义和归因。
- 可选重规划校验失败时，丢弃该重规划并记录原因。主要复核结论仍独立校验。

这些约束适用于共用进化流程。具体触发条件、工具和保护动作从每个实验的 TRAIN
证据中提出。使用 `git revert <变更提交>` 可在包含该提交的分支上撤销这次变更。
如需原样复现旧算法，使用上述原始源码版本。已有运行按记录的源码指纹恢复；
用不同算法做对照时使用新的 run ID。

### 算法变更记录 · 2026-12-01

回退基线为 `25bb865`。变更单独记录在 `Ground candidate admission and grading evidence`
提交，包含该提交的分支可以用 `git revert <变更提交>` 回退。

- 有触发条件的提案和修订在编辑前都经过 Main Agent 的准入审查。审查引用入选的
  TRAIN 失败轨迹，判断触发是否足够早，动作能否覆盖失败。若存在入选的独立成功
  轨迹，审查也要引用它并评估应保留的行为。程序校验引用和判断状态，证据不足或
  格式在重试后仍无效的候选会留下拒绝记录。
- 复核接收每条轨迹实际送评的材料类型和可用的评分维度。既有记录缺少来源时记为
  未知。比较时分别说明动作变化和评分变化，评分依据与模型行为用同一轨迹引用关联。

跨任务回放使用历史 TRAIN 轨迹。带源码指纹的旧运行使用其原始版本，复跑使用新
run ID。

### 候选入池补充 · 2026-12-01

回退基线为 `e2f2b3d`。变更单独记录在 `Allow mixed TRAIN evidence in candidate selection`
提交，可用 `git revert <变更提交>` 回退。

候选引用的同一 TRAIN 任务有成功和失败轨迹时，该任务也可作为待改善任务进入准入。
待改善的依据仍是该候选实际引用的失败轨迹。后续触发条件审查、配对验证及采用标准保持原样。

### DataClaw 复跑前修复 · 2026-12-01

- 评审在已有重试次数或预算内仍未生成可采用的决策时，记为 `review_pending`。保留父版、
  既有配对轨迹和失败分类。明确的采用或拒绝由现有规则验证。
- 定向修订可引用同一父版之下已测试子版本的可归因回退。筛选使用已评分的配对数据，
  执行与正式采用继续对照当前父版。修订器可读取已测试改动作为参照。
- 完整实验按阶段保存完成记录，校验已完成 TRAIN 的提交摘要，测试恢复时只运行缺失阶段。
  已知的阿里云瞬时限流采用有限退避，额度耗尽继续显式失败。
- 原生轨迹与逐题摘要记录主会话末次结束原因、实际请求输出上限和送评来源。候选历史
  带加载预检结论。模型、评分、重复次数和采用门槛沿用冻结配置。

改动分为恢复与代理、候选复核与证据两组提交。回退基线为 `487123b`。

### 有界诊断与独立提案验证 · 2026-12-01

这是通用进化流程变更，适用于所有适配器。变更前基线为 `77a471b`。源码回退可整体 revert
本次提交，或从该基线创建独立运行。已启动实验继续使用各自冻结的源码与配置。

诊断处理 Analyzer 中尚未形成候选的疑点，以及没有归入问题的失败经验。按受影响失败任务数、
分析优先级排序，默认最多检查 3 个问题，总计最多 6 个 creation，每个问题最多两次尝试。
优先复查同题成功与失败并存的证据，存在同类其他任务的成功轨迹时加入对照。
开始诊断前保留一轮完整初筛与独立确认的预算。

诊断只能读取本 run 的 TRAIN 记录。输入包含原有的可见工具结果与未截断会话，工具权限为
`read`。按上下文容量保守估算，超限时整题移出并记录，单题过大时记录 `input_too_large`。
它可以检查已记录取数、计算、终止与交付行为。数据字典或新的业务查询结果缺失时，结果为
`blocked`，必须列出缺失证据。当前版本尚不执行额外 SQL 或业务工具探针。

`ready` 表示形成了可检验假设，进入原有的准入、加载预检、配对初筛和确认。诊断候选与
普通候选使用同样的晋升规则。结果保存在 `diagnostics/`，最终经验处置引用诊断状态与原记录。
断点恢复读取内容摘要一致的诊断产物或已返回的模型输出。初始分析跨 run 复用时，沿用原有
基线分析计费，诊断属于新 run 的独立、有上限的阶段。

同一批提案绑定初始父版本，当前按顺序执行。A 被选中后，基于 v0 提出的 B 仍从 v0 编辑和
验证。B 通过父版验证后，使用新采样与 A 直接配对，题集还包含 A 已改善的题。
复核看到 A 到 B 的完整文件差异及移除 A 的影响。已改善题的分数或通过次数下降时保留 A，
该规则也支持 `mean_reward`。切换比较产生的 revision/replan 不进入原父版候选池。
预算规划包含这次比较，比较尚未完成时保留既有胜出版。此批次结束后提交选中的分支，
自动在胜出版重新分析并生成下一代提案属于后续扩展。

整轮候选共享控制器状态，当前仅将配对 rollout、经验分组和两路复核并行。
同父 v0 初筛复用冻结基线，独立确认使用新采样。复核输入默认保留本次测试题涉及的基线
经验与候选来源经验，以及全部本次比较和评分记录，减少重复读取无关基线经验的成本。
各开关写入 `evolution_options.json`，恢复时必须匹配。

复核缓存按实际决策、比较结果、两路分析、参照指标与评分契约的内容摘要匹配。
等价内容重写或余额减少继续复用已完成决策，证据内容变化才重新复核。
兄弟切换上下文同时记录文件与 manifest 的变化，涵盖 MCP 工具描述。
胜出版保护题保留相对原父版确认的收益，以及相对上一胜出版的收益。

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `HAI_DIAGNOSTIC_CREATION_LIMIT` | `6` | 诊断 creation 总上限，`0` 关闭 |
| `HAI_DIAGNOSTIC_PROBLEM_LIMIT` | `3` | 最多诊断问题数 |
| `HAI_DIAGNOSTIC_TASK_LIMIT` | `3` | 单个诊断最多读取题数，含成功对照 |
| `HAI_PROPOSAL_PARENT_MODE` | `independent` | `cumulative` 选择旧的逐轮累加方式 |
| `HAI_POST_ANALYSIS_SCOPE` | `relevant` | `all` 选择整份基线经验输入 |

新实验设置诊断上限 `0`、父版模式 `cumulative`、复核范围 `all` 可以对照变更前的流程设置。
这些选项可写进服务器 runtime profile 的 `[environment]`，模型、工具与评分由原配置提供。

---

## 4. Creation budget（`budget.py`）

一次 run 能开启的"隔离智能会话"总数是硬上限，默认 200
（`HAI_TOTAL_CREATION_BUDGET`）。

- 基线的 `30 × TRAIN_ROLLOUT_REPEATS` 次会话在 run 开始时就预扣为 `baseline_used`。
- 之后每一次智能会话单独计费，带 reason 落盘到 `creation_budget.json`。
- 预算文件用 `fcntl` 加锁，进程被杀掉后重启会调用
  `recover_interrupted_jobs()` 回收未结算的会话。
- Main Agent 在开新一轮之前会先算这一轮的完整成本
  （preflight + screen + confirm + `ITERATION_RETRY_BUFFER_CREATIONS = 3` 的重试缓冲）；
  预算不够就降级评测模式或直接收尾，不会开一轮做到一半没钱。

---

## 5. 产物布局

```
runs/
├── train/<run-id>/                     TRAIN 自迭代
│   ├── workflow_fingerprint.json       本次 run 的源码指纹
│   ├── controller_state.json           阶段 checkpoint（恢复用）
│   ├── creation_budget.json            会话计量账本
│   ├── baseline/                       baseline event 及复用记录
│   ├── discovery/                      task 分类 + harness query 报告
│   ├── experience/                     reusable / needs_adjustment 段落
│   ├── analyzer/                       归因后的候选组合
│   ├── main_agent/                     每轮决策、preflight 报告、review
│   ├── harness_editor/                 每个候选的工作区快照与 diff
│   ├── rollout_evidence/               逐 trial 轨迹 + API trace
│   ├── submission/final.json           最终选定版本
│   └── CURRENT_HEAD.txt                冠军指针
├── test_baselines/<run-id>/<harness>/  blind TEST 基线
└── test_candidates/<run-id>/<harness>/ blind TEST 候选
```

TRAIN 与 TEST 是两棵完全独立的树。控制器只写 `train/`，只读 `train/`。

---

## 6. 支持的 harness

支持的 harness 恰好是 `--harness` 开放的三个，没有别的：

| harness | 适配器 |
| --- | --- |
| opencode | `opencode_harness.py` / `opencode_runtime.py` |
| codex | `harness_query_adapters.py` |
| pi | `harness_query_adapters.py` |

### 共享驱动层

跨 harness 的 benchmark 执行由共享驱动层承载：

| 模块 | 谁依赖它 | 它做什么 |
| --- | --- | --- |
| `benchmarks/crm_eval.py` | FDABench 等原生 OpenCode 生命周期 | harness 准备、进程执行与消息提取 |
| `harnesses/native_harness_driver.py` | 原生 benchmark | 拉起 harness 二进制、运行 provider 代理，并把各家 session 格式解析成 `HarnessTurn` |

这些模块参与对应 benchmark 的 runtime fingerprint。

### 分析协议与证据闭环 · 2026-12-02

后续两项通用算法修正：候选目标与评分成功条件对齐，以及复用 TRAIN pilot 检查真实局部行为后
再扩大验证。完整动机、creation成本、证据不足的处理和回退基线见
[任务成功恢复门控变更记录](RECOVERY-GATES.zh-CN.md)。加载成功不代表优化成功，局部复核不能代替晋升验证。

变更前固定基线 `048a117`。这次同时包含工程修复和通用进化流程变更，不能称为仅基础设施修改。
保持原评分器、独立父版本、正式晋升与回归保护条件；未证明新的算法已经带来分数提升。

- Analyzer 共享非空 channel_plan 字段约束；失败重试保留原输出和精确错误，不从 coverage
  合成默认组件。语义选择必须由分析角色基于证据作出。
- 原语义分组继续保留，再按经验数/字节上限拆成执行批次；adjustment 不再最多只执行4组。
  每组保存输入摘要和完成/失败状态；完整有效组可恢复，未完成覆盖不允许冒充成功。
- Main Agent 获得只读 TRAIN 证据索引和页，可检查所选失败及独立控制。准入的失败引用可来自
  声明转换任务的实际失败，不再强制它预先包含在成功经验引用中；并不自动认定该失败可修。
- 诊断将长会话按消息分页，并提供实际送评正文、页哈希和完整片段索引。选择所需页，不能把
  读索引等同读完全部轨迹；缺必要证据必须保留。短 trial 别名仅严格映射到控制器提供的引用。
  OpenCode 仅把指定 run 的 Experience 目录文件复制到隔离只读输入；Codex 继续受原 inline
  总量上限约束，超限在模型调用前失败，不静默丢页。未增加 SQL/网络/TEST 或评分参考权限。
- 复核显式接收既有 host 加载预检证据；加载不是服从，更不是有效性证明。
- DataClaw 单独更新公开提交契约到v2：机器答案 answer.txt，解释另存；明确数值、判断和实体
  格式。规则不从参考答案生成，scorer未改。执行契约改变必须新跑baseline，不能用旧基线
  衡量此次自进化收益，不能对比旧63.3%就宣称进化提分。

按组修复而不是宽松接受坏输出；本次没有自动采用平局候选、强行组合兄弟方案或扩大预算。
回退整个变更提交或用 `048a117` 独立源码运行可对照；旧运行继续按其冻结源码恢复。

#### 提交标签命名空间补充 · 2026-12-02

`efe5902` 的真实诊断发现v2还允许把完整比较选项当成实体名，缺少公开序列化定义。
在候选验证前停止该轮，保留30次基线和所有分析证据；不把其余预算清零。
DataClaw契约v3明确公司/基准比较的标签为公司名、`industry`或`Equal`，两个行业比较采用
类别名而非完整指标短语。属于公开的答案命名空间，不含任何题号、正确选择或参考答案。
不修改scorer，不从TEST反馈生成规则；必须建立全新基线。经验提取允许识别公开格式违规，
仍不得猜测隐藏评分逻辑。此次适配收益与自进化收益分开报告。
停止路径仅忽略进程身份已消失的信号竞争；真实存活进程的PermissionError仍明确失败，
没有提权或扩大权限。

#### 完整训练基线满分即结束 · 2026-12-02

按用户明确要求，所有配置的TRAIN题及独立重复均完成评分、每次reward均为1、
没有基础设施错误时，在Discovery之前直接发布初始v0并结束；现有编排因此跳过TEST。
逐份核对真实TRAIN轨迹，不凭四舍五入后的100%、pass@2满分或部分完成的汇总提前结束。
不适用于以此前候选为起点的incumbent恢复路径，避免把v0基线误当成导入冠军的成绩。
仅适用于当前以得分/通过率为目标的流程，不宣称成本、速度或泛化效果已达最优。
这是一项通用停止规则变更，单独提交，可直接revert回退；不重新运行或改写旧实验的冻结源码指纹。

#### 正常空提交与执行故障分离 · 2026-12-02

Medium20真实候选正常结束，主动留下空answer.txt并写出解释；共享native runner却在评分前
抛出Empty generated report，误记基础设施故障并触发重复执行。删除这个输出内容非空前置条件，
完整执行、固定输入和usage检查仍保留；包括空字符串在内的实际提交交由原benchmark评分器判断。
存在空答案文件时仍优先使用文件，不用聊天解释代替，不改DataClaw评分器或参考答案。
DataClaw空答案因此为0分的模型提交，不是基础设施异常；真实传输、执行、评分器错误仍明确报错。
以真实故障的空提交和30份非空TRAIN答案做零调用核对，后者原分数全部保持。
旧运行停止并保留失败尝试，不改旧轨迹/指纹。恢复须使用新run，显式记录兼容基线与分析缓存复用，
累计已消耗预算；不得把旧候选的运行记录伪装成新源码执行。
停止时增加进程组成员核对，只有无存活成员的组可忽略信号权限异常；真实存活组仍失败并报告组号。
这是工程分类修复，不改变候选生成、准入、提升门槛或评分规则，可单独revert。
恢复的零调用预检还发现旧分析复用器把domain当作benchmark标识；DataClaw使用显式cell字段。
复用校验现优先cell，保留旧domain格式兼容，仍拒绝不同benchmark及不同轨迹/分析源码。
