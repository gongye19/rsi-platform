# RSI Platform 架构与扩展

一次 CLI 调用管理一个实验。平台控制实验条件、权限、试跑预算和验收，Docker 容器运行优化算法，业务服务在自己的环境里执行完整任务。[交互架构图](architecture.html) · [运行手册](runbook.md) · [数据契约](data-contracts.md)

```mermaid
flowchart LR
    CLI[CLI 与实验配置] --> App[实验编排]
    Bench[冻结题包与评分器] <--> App
    Git[(Harness 仓库)] -->|基线 SHA| App
    App <-->|候选与受限反馈| Worker[算法沙箱]
    App -->|公开任务与候选| Biz[业务 Agent]
    Biz -->|结果、加载回执和 Trace| App
    App --> Runs[(候选目录、账本与归档)]
    App -->|验收通过| Files[完整 harness 目录]
    Files -->|人工运行 publish.py| Git
    Git -->|固定 tag| Prod[正式部署]
```

## 一次实验经过哪些代码

| 阶段 | 入口 | 关键约束 |
| --- | --- | --- |
| 装配 | [CLI](../../backend/rsi_platform/cli.py) → [命令](../../backend/rsi_platform/application/commands/experiment.py) → [配置](../../backend/rsi_platform/application/setup/config.py) | 将登记项解析成实验依赖，核对业务能力、基线、题包与算法版本。 |
| 预检 | [计划](../../backend/rsi_platform/application/experiments/resolve.py) · [实验锁](../../backend/rsi_platform/application/experiments/lock.py) | 核对编辑范围、预算和沙箱启动消息。运行时重新核验预检锁，同次运行复用已核验的计划。 |
| 搜索 | [算法宿主](../../backend/rsi_platform/integrations/optimizers/host.py) · [沙箱](../../backend/rsi_platform/infrastructure/optimizer/sandbox.py) | 算法经宿主请求评测和反思。宿主核对候选、可见分集、模型次数和导出权限。 |
| 执行 | [试跑调度](../../backend/rsi_platform/application/experiments/trials.py) · [业务 HTTP](../../backend/rsi_platform/integrations/businesses/http_runner.py) | 先保存候选目录、登记候选，再为每题预留请求并发送完整文件。核对实际加载回执、证据及版本后评分。 |
| 验收 | [实验编排](../../backend/rsi_platform/application/experiments/run.py) · [评分比较](../../backend/rsi_platform/application/experiments/comparison.py) | 冻结候选，独立重跑基线和候选。只在通过时生成验收包。 |
| 存档与发布 | [账本](../../backend/rsi_platform/infrastructure/ledger.py) · [手动发布](../../backend/rsi_platform/application/commands/publish.py) · [候选目录](../../backend/rsi_platform/application/releases/versions.py) | 实验结论与归档状态均在 experiments。候选文件在 `candidates/<id>/`，短评分反馈归 trials。验收通过后[导出目录](../../backend/rsi_platform/application/releases/export.py)。发布只用该目录和指定的远端仓库。 |

[包依赖测试](../../tests/architecture/test_package_boundaries.py)检查跨层导入和插件隔离，确保业务接收器能独立于算法和评分依赖加载。

[四表关系与查询](data-contracts.md#rsi-的四张表) · 一张共享题集快照表，每次运行的账本保存实验、候选和试跑。归档文件明细由索引保存。

## 配置与身份

- 平台配置按 `--config`、`RSI_CONFIG`、锁记录的路径、当前目录的 `configs/platform.toml` 依次选择。明确指定的文件不可用时立即报错。相对路径基于声明文件解析。
- [平台模板](../../configs/platform.example.toml)登记业务、仓库、题包和模型。新旧格式在[配置入口](../../backend/rsi_platform/application/setup/platform.py)汇入同一套登记校验。短名只用于查找，实验锁保留完整版本。业务指定默认题包，实验设置按字段覆盖共享默认值。
- 现有配置可继续使用。同一类登记只能选一种格式。迁移 `[businesses."invoice-staging@v1"]` 时，用 `[[business]]`、`name = "invoice"` 和 `ref = "invoice-staging@v1"` 保留身份。只改注释不改变配置摘要。迁移字段或升级平台代码后，使用 `--lock` 的实验需重新预检和审批。
- [Workflow 选题](../../backend/rsi_platform/integrations/benchmarks/workflow.py)通过 SQLite 只读连接查询 Workflow 的 `cases` 表。RSI 按单个来源版本、指定或最新修订和核验条件选题，分组并冻结逐题版本、核查状态和评分规则。[试跑](../../backend/rsi_platform/application/experiments/trials.py)按题传递版本并核对回执。同一实验的所有请求使用同一来源版本。业务 Agent 负责解析环境并加载本次上传的 Harness。独立固定题包沿用能力查询。
- `runtime_lock` 固定运行时版本、源码和制品，`benchmark_lock` 固定题包与评分身份，`lock_digest` 标识整轮实验条件。`worker` 是反思模型，业务模型由业务端执行。
- `run_id` 是目录名，`execution_id` 区分同名运行。`candidate_id` 标识候选，`request_id` 关联一次试跑的回执、Trace、附件与评分。网络重发沿用请求 ID，新增试跑分配新 ID。

## 算法与 Harness 版本组合

| OpenCode | GEPA v1 | RRSI v1 |
| --- | --- | --- |
| 1.18.31、1.18.32 | 项目规则、`agent.<id>.prompt`、已有或预留 Skill 的正文 | 规则、Agent 提示与委派说明、步数、完整 Skill、子 Agent、工具和 Hook 文件 |
| 2.5.1 | 项目规则、`agents.<id>.system`、已有或预留 Skill 的正文 | 同类原生资源，工具和 Hook 通过插件加载 |

`rsi catalog` 列出已登记的组合。`discover` 和实验选择共用基线索引和兼容规则。技能模式解析为已有资源的编辑范围和新增槽位数。Harness 按基线分配未占用路径，再按算法权限校验。重放沿用冻结路径。`preflight` 的 `selection` 给出实际可写范围。扩展时在[实验模板目录](../../configs/experiments/)按算法、算法版本、Harness 和运行时版本维护每个组合的唯一示例，由[示例测试](../../tests/integration/test_config_examples.py)核对。[版本目录对照](../external/opencode-harness-template.md) · [算法清单](../../backend/rsi_platform/integrations/optimizers/plugins/)

## 修改功能时从哪里入手

[CLI](../../backend/rsi_platform/cli.py)解析参数、分派命令和显示错误。[应用层](../../backend/rsi_platform/application/)编排流程，[集成层](../../backend/rsi_platform/integrations/)对接具体系统，[基础设施](../../backend/rsi_platform/infrastructure/)负责存储、日志和进程。新增功能优先放到已有职责下。

| 要改什么 | 从哪里改 |
| --- | --- |
| 配置和默认值 | [平台配置](../../backend/rsi_platform/application/setup/platform.py)处理共享路径和默认项，[实验登记](../../backend/rsi_platform/application/setup/registrations.py)解析引用和覆盖项，[装配](../../backend/rsi_platform/application/setup/config.py)检查依赖。 |
| Harness 版本和编辑范围 | [运行时目录](../../backend/rsi_platform/integrations/harnesses/runtimes/)按家族存放版本、映射、审计和[原生编辑规则](../../backend/rsi_platform/integrations/harnesses/runtimes/opencode/edits.py)。[资源清单](../../backend/rsi_platform/integrations/harnesses/inventory.py)发现目标，[授权包](../../backend/rsi_platform/integrations/harnesses/bundle.py)限制变更。 |
| Git 基线和交付 | [工作区](../../backend/rsi_platform/integrations/harnesses/checkout.py)负责路径转换与初始文件，[仓库](../../backend/rsi_platform/integrations/harnesses/repository.py)读写提交和引用，[Git 传输](../../backend/rsi_platform/integrations/harnesses/git_transport.py)处理工作区状态和附注 Tag 的验收记录，[发布脚本](../../publish.py)接收交付目录和目标仓库。 |
| 算法行为和镜像 | [插件目录](../../backend/rsi_platform/integrations/optimizers/plugins/)内的 `host.py` 校验参数与预算，`guest.py` 运行算法。版本、兼容清单和专用 [Dockerfile](../../backend/rsi_platform/integrations/optimizers/plugins/rrsi/Dockerfile)随插件维护。[通用沙箱](../../backend/rsi_platform/infrastructure/optimizer/sandbox.py)负责容器隔离和通信。 |
| 题包和评分 | [命令](../../backend/rsi_platform/application/commands/benchmark.py)选择来源与登记库，[Benchmark](../../backend/rsi_platform/integrations/benchmarks/)处理快照与评分，[反馈适配器](../../backend/rsi_platform/integrations/optimizers/benchmark.py)控制算法能看到的内容。 |
| 业务接入与 Trace | [业务客户端](../../backend/rsi_platform/integrations/businesses/)处理请求、加载回执和 Trace 转换。[接收器](../../backend/rsi_platform/receiver/)提供业务侧公开接口，双方共享[数据协议](../../backend/rsi_platform/protocols/)。 |
| 日志与归档 | [进度](../../backend/rsi_platform/infrastructure/progress.py)写终端和 `run.log`，[账本](../../backend/rsi_platform/infrastructure/ledger.py)记试跑与状态，[归档](../../backend/rsi_platform/infrastructure/artifacts.py)统一构建、重建和核验索引。 |

## 后续维护边界

目前使用单进程 CLI、每次实验一份 SQLite 账本和一组候选目录。强制终止后不支持自动续跑。

| 扩展方向 | 要验证的边界 |
| --- | --- |
| 新 Harness 或算法 | 显式登记兼容组合，验证目标权限、实际加载证据、预算和回放。算法实现或原生编辑规则变更后重新预检。 |
| 无评分信号 | [证据快照](data-contracts.md#证据快照)能支持离线提案。两个内置算法都需要 Benchmark，目前只有[测试插件](../../tests/integration/test_evidence_experiment.py)验证该路径。历史 Trace 可以支持问题定位，正式发布仍需独立验收。 |
| 整仓优化 | 当前仅支持受限的 UTF-8 Harness 文件。未来需要独立的基线 SHA、补丁、隔离工作树、构建与外部测试、产物身份和交付流程。预算、账本与证据可以复用。 |

## 开发验证

在仓库根目录执行。类型检查要求命令行能找到 Pyright。传入 `fetch-optimizer` 获取的两个固定版本源码包，[检查脚本](../../tests/architecture/check_types.py)校验摘要并临时解包，提供沙箱专用模块。

```sh
uv run python -m unittest discover -s tests -q
uv run python tests/architecture/check_types.py --gepa /path/to/gepa.tar.gz --rrsi /path/to/rrsi.tar.gz
```

涉及运行时或交付的改动，再跑[本机联调](../quickstart.md#本机联调案例)。[业务启动测试](../../tests/e2e/opencode_startup.py)验证真实接收器按 tag 加载及回滚，[外部题包测试](../../tests/e2e/external_benchmarks/)验证原评分服务。
