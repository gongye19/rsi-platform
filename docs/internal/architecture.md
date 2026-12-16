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
    App --> Runs[(本地 Git、账本与归档)]
    Runs -->|人工批准后发布| Git
    Git -->|固定 tag| Prod[正式部署]
```

## 一次实验经过哪些代码

| 阶段 | 入口 | 关键约束 |
| --- | --- | --- |
| 装配 | [CLI](../../backend/rsi_platform/cli.py) → [命令](../../backend/rsi_platform/application/commands/experiment.py) → [配置](../../backend/rsi_platform/application/setup/config.py) | 将登记项解析成实验依赖，核对业务能力、基线、题包与算法版本。 |
| 预检 | [计划](../../backend/rsi_platform/application/experiments/resolve.py) · [实验锁](../../backend/rsi_platform/application/experiments/lock.py) | 核对编辑范围、预算和沙箱启动消息。运行时重新核验预检锁，同次运行复用已核验的计划。 |
| 搜索 | [算法宿主](../../backend/rsi_platform/integrations/optimizers/host.py) · [沙箱](../../backend/rsi_platform/infrastructure/optimizer/sandbox.py) | 算法经宿主请求评测和反思。宿主核对候选、可见分集、模型次数和导出权限。 |
| 执行 | [试跑调度](../../backend/rsi_platform/application/experiments/trials.py) · [业务 HTTP](../../backend/rsi_platform/integrations/businesses/http_runner.py) | 先登记请求，再按本地 Git SHA 发送候选。核对实际加载回执、证据及版本后评分。 |
| 验收 | [实验编排](../../backend/rsi_platform/application/experiments/run.py) · [评分比较](../../backend/rsi_platform/application/experiments/comparison.py) | 冻结候选，独立重跑基线和候选。只在通过时生成验收包。 |
| 存档与发布 | [账本](../../backend/rsi_platform/infrastructure/ledger.py) · [发布检查](../../backend/rsi_platform/application/commands/publish.py) · [Git 版本](../../backend/rsi_platform/application/releases/versions.py) | 实验结论与归档状态分别记录。人工发布前重新核验证据和交付目标。 |

[接收器](../../backend/rsi_platform/receiver/)可以在业务端独立加载。平台和接收器共享[协议](../../backend/rsi_platform/protocols/)与 Harness 校验逻辑。业务服务无需安装优化器或评分依赖。[包依赖测试](../../tests/architecture/test_package_boundaries.py)约束跨层导入。

## 统一配置入口设计

- 平台配置按 `--config`、`RSI_CONFIG`、锁记录的路径、当前目录的 `configs/platform.toml` 依次选择。明确指定的文件不可用时立即报错。相对路径基于声明文件解析。
- [平台模板](../../configs/platform.example.toml)登记业务、仓库、题包、反思模型和算法制品。实验按 `id@version` 引用。预算、验收和采集按字段从实验、共享默认、平台默认依次取值。
- `runtime_lock` 固定运行时版本、源码和制品，`benchmark_lock` 固定题包与评分身份，`lock_digest` 标识整轮实验条件。`worker` 是反思模型，业务模型由业务端执行。
- `run_id` 是目录名，`execution_id` 区分同名运行。`candidate_id` 标识候选，`request_id` 关联一次试跑的回执、Trace、附件与评分。网络重发沿用请求 ID，新增试跑分配新 ID。

## 算法与 Harness 版本组合

| OpenCode | GEPA v1 | RRSI v1 |
| --- | --- | --- |
| 1.18.31、1.18.32 | 项目规则、`agent.<id>.prompt`、Skill 正文 | 规则、Agent 提示与委派说明、步数、完整 Skill、子 Agent、工具和 Hook 文件 |
| 2.5.1 | 项目规则、`agents.<id>.system`、Skill 正文 | 同类原生资源，工具和 Hook 通过插件加载 |

`rsi catalog` 列出已登记的组合，`discover` 列出实际基线资源，`preflight` 的 `selection` 给出本轮可写范围。真实可用性还取决于业务接收器能否提供对应的加载证据。[版本目录对照](../external/opencode-harness-template.md) · [算法清单](../../backend/rsi_platform/integrations/optimizers/plugins/)

## 后续维护边界

目前保留单进程 CLI、每次实验一份 SQLite 账本和本地 Git。强制终止后不支持自动续跑。以下是后续需求对应的改动位置。

| 需求 | 复用和新增工作 |
| --- | --- |
| 新 Harness | 在[运行时映射](../../backend/rsi_platform/integrations/harnesses/runtimes/)中登记版本、路径和选择器。用真实运行时验证加载、实际消费证据和回放，更新算法兼容清单。 |
| 新算法 | 在[插件](../../backend/rsi_platform/integrations/optimizers/plugins/)内维护种群、变异和选优。宿主负责授权、最坏试跑预算、受限反馈和已评测候选检查。 |
| 新 Benchmark | 复用[导入、快照和评分](../../backend/rsi_platform/integrations/benchmarks/)，定义评分范围、版本、失败处理和公开字段。 |
| 无评分信号 | [证据快照](data-contracts.md#证据快照)能支持离线提案。两个内置算法都需要 Benchmark，目前只有[测试插件](../../tests/integration/test_evidence_experiment.py)验证该路径。历史 Trace 可以支持问题定位，正式发布仍需独立验收。 |
| 整仓优化 | 当前仅支持受限的 UTF-8 Harness 文件。未来需要独立的基线 SHA、补丁、隔离工作树、构建与外部测试、产物身份和交付流程。预算、账本与证据可以复用。 |

## 开发验证

在仓库根目录执行。类型检查要求命令行能找到 Pyright。传入 `fetch-optimizer` 获取的两个固定版本源码包，[检查脚本](../../tests/architecture/check_types.py)校验摘要并临时解包，提供沙箱专用模块。

```sh
uv run python -m unittest discover -s tests -q
uv run python tests/architecture/check_types.py --gepa /path/to/gepa.tar.gz --rrsi /path/to/rrsi.tar.gz
```

涉及运行时或交付的改动，再跑[本机联调](../quickstart.md#本机联调案例)。[业务启动测试](../../tests/e2e/opencode_startup.py)验证真实接收器按 tag 加载及回滚，[外部题包测试](../../tests/e2e/external_benchmarks/)验证原评分服务。
