# 实验配置参考

从 [GEPA](../../configs/experiments/gepa/) 或 [RRSI](../../configs/experiments/rrsi/) 目录按算法版本、Harness 和运行时版本选一份模板，复制为 `configs/experiment.toml`。[服务器指南](server-first-run.md#实验配置-configsexperimenttoml)列出三种技能模式。以下配置按需添加。

在模板的 `components` 数组中按行选择组件，至少保留一项。`"skills"` 等同于顶层 `skills = "existing"`，两种写法任选一种。只使用顶层技能模式时删除整个数组。旧文件显式写了 `schema = "rsi.experiment.v1"` 且未指定范围时，仍会自动选择全部兼容资源。

## 选择业务和版本

这些字段写在第一个 `[表名]` 之前。模板已有的字段直接改值。只有一项或已有默认值时可省略。`optimizer` 仍需指定，可写短名或 `gepa@v1` 等固定版本。实验格式默认 `rsi.experiment.v1`。

```toml
business = "invoice"                  # 平台登记的业务短名
slot = "invoice"                      # 业务的 Harness 加载槽位
benchmark = "payable"                 # 覆盖业务默认题包
worker = "reflection"                 # 反思模型短名
expected_runtime = "opencode@1.18.32" # 校验业务实际版本，不负责切换版本
```

## 从 Workflow 选题

选题由 RSI 主动发起，生成题目后即可选取。搜索与回放各自创建实验记录，可共用同一份[题集快照](data-contracts.md#rsi-的四张表)。

RSI 直接读取同机 Workflow 数据库，执行任务时调用业务 Agent。业务数据管理由业务 Agent 在执行时访问。旧配置请移除业务条目下的 `agent_data`，使用每题版本重新预检，旧的单环境 Workflow 锁不能用于本流程。

在平台 TOML 中为每个业务登记对应的 SQLite 文件。相对路径以配置文件所在目录为准。下例假设配置位于 `rsi-platform/configs/platform.toml`，两个项目在同一父目录。RSI 进程需要能访问数据库目录及 SQLite 的 WAL 文件。在已有业务的 Harness 槽位填入运行时标识和实际制品摘要，供本地读取精简版 `harness.json`。以下是联调示例，仓库、业务连接、优化器和 Worker 沿用现有登记。

```toml
[benchmarks."battery@workflow".source]
path = "../../benchmark-workflow/data/sqlite/workflow.sqlite"

[businesses."lithium@v1".slots.opencode]
harness_repository = "lithium@v1"
runtime_id = "battery.runtime"
artifact_digest = "7b8a791fb3480a9baf8efbb7cbce1be9c9583aa9c715890bb413bc7a93228a3d"
```

每次实验在 TOML 顶层指定一个正整数来源版本。要比较两个来源版本，分别创建两次实验。业务的 `agent_id` 必须与 Workflow 的 `business_id` 一致。显式指定一个基线标签或完整提交号，二选一。基线独立于题目来源。

```toml
benchmark = "battery@workflow"
source_version_id = 105
review_status = "all"           # 包括退回。也可用 approved、unreviewed、rejected
# case_revisions = { B02 = 2 }  # 可选，仅 B02 固定为第 2 版，其他题仍取最新
# validation_case_ids = ["B01"]  # 可选。其余题自动归入 train

[baseline]
tag = "v1"
# 也可删除 tag，改用 commit = "完整 Git SHA"
```

```sh
rsi preflight configs/experiment.toml --write-lock preflight.json
rsi run --lock preflight.json --run-id workflow-001
```

1. 预检时 RSI 以 `mode=ro` 打开 SQLite 文件，按 `source_version_id` 查询 `cases.version_id`，按题号取最新修订或 `case_revisions` 指定的修订，然后筛核验状态。每个题号最多出现一次。
   `all` 包含全部状态，`approved` 只取没问题，`unreviewed` 只取未核验，`rejected` 只取有问题。不会为匹配状态自动回选旧版。指定的修订缺失、来源不符或与状态条件冲突时，预检报错。
   旧实验的 `reviewed_only = true/false` 分别对应 `approved/all`。新配置只写 `review_status`，预检后变更条件需要重新冻结。
2. RSI 将题面文本相同的题目归为一组，按输入摘要排序，取约 20% 的组用于验证（至少一组），其余用于训练。可用 `validation_case_ids` 手动指定验证题，其余为训练题。需至少两组不同输入，拒绝未知题号、空集合、重复题号和跨集合相同输入。这里使用现有 `train` 与 `val`，验证集也用于独立验收。预检将分组、修订、来源版本、核查结果、题面和私有规则写入本地快照，锁定筛选条件、题集摘要和 Git 基线。重新选题或重新分组需要新预检。同一个来源版本仍可能新增题目、修改规则或发生核查状态变化。锁定后按快照执行。
3. 每次提交任务时，RSI 用 `X-Platform-Version-Id` 传递该题的来源。业务 Agent 在对应环境中自行查询数据和规程，使用本次上传的 Harness。运行时需要支持这一候选。无法执行时返回错误，禁止回退到其他版本。
4. RSI 核对回执版本和实际加载的候选后计分。重试、验收和回放沿用冻结题目，仍由业务 Agent 加载指定版本。模拟评分器 `mock_rubric` 只做程序检查和关键词判分。

**旧配置迁移**　将 Workflow 来源的 `base_url` 和 `token_env` 替换为 `path`。旧配置的 `source_version_ids` 数组须改成单个 `source_version_id` 并重新预检。原有实验锁和快照保留，历史实验可用当时的 RSI 版本回放。旧格式的 Workflow 快照如果包含题目附件，需先将依赖附件的题目改写为可独立查询的问题，再重新预检并创建实验。

[联调示例](../../../benchmark-workflow/docs/agent-data-version-alignment.md) 从三个版本共五题中只选 105。默认选入 B01、B02、B04，仅核查通过时选入 B01、B04。两种配置都指定 B01 为验证题。启动 Docker 后可运行 `PYTHONPATH="$PWD/backend" .venv/bin/python tests/e2e/platform_version.py --output runs/single-version-demo`。使用未创建的输出目录，可加 `--source` 指定本地 GEPA 源码归档。

## 精确授权

需要限定某一份文件、精确到字段、指定其他目录或允许删除时才用 `targets`。用它替换 `components`、`skills` 和 `skill_slots`。已有资源的 `id` 从 `rsi discover` 复制，`operation` 决定可以执行的操作。数组下标还需要顶层 `baseline_digest` 固定基线。

GEPA v1 只替换规则、JSON 提示词或已有技能的正文。OpenCode 1.18.x 的提示词路径是 `agent/build/prompt`，2.5.1 用 `agents/build/system`。新技能可指定其他受支持的路径。

```toml
targets = [
  { id = "system_prompt:project/opencode.json#agent/build/prompt", operation = "replace_text" },
  { id = "skills:skills/invoice/SKILL.md", operation = "replace_skill_body" },
  { component = "skills", path = "project/.opencode/skills/invoice-audit/SKILL.md", operation = "create_text_file", description = "核对税额" },
]
```

RRSI v1 允许编辑原生资源。`choices` 限制字段取值。新增文件须写明类别及未占用路径。删除权限应单独审核。

```toml
targets = [
  { id = "execution_policy:project/opencode.json#agent/build/steps", operation = "replace_native_resource", choices = [4, 6] },
  # { component = "agent_definitions", path = "project/.opencode/agents/invoice-checker.md", operation = "create_native_file" },
  # { id = "skills:skills/obsolete/SKILL.md", operation = "delete_native_file" },
]
```

## 算法参数

保留一个 `[parameters]` 表，只复制本轮要调整的行。两种算法的 `timeout_seconds` 都是算法沙箱超时，业务和模型请求另设超时。

### GEPA v1

```toml
[parameters]
reflection_minibatch_size = 3  # 一次反思抽取的训练题数
seed = 0                       # 算法采样随机种子，不控制业务模型
timeout_seconds = 1800         # 沙箱超时秒数
```

### RRSI v1

除 `delta` 外列出默认值。保留自动校准时省略 `delta`。

```toml
[parameters]
T = 1                        # 搜索轮数上限
m = 1                        # 每轮生成的候选数，范围 1 到 8
k = 2                        # 每道训练题的试跑次数，自动校准时至少为 2
b_min = 1                    # 单个候选包含的改动机制数下限
b_max = 4                    # 单个候选包含的改动机制数上限，不能小于 b_min
w = 3                        # 判断搜索停滞的历史窗口长度
n_fail_traces = 4            # 用于生成改进建议的失败轨迹数量
n_success_traces = 2         # 用于对照的成功轨迹数量
smoke_tasks = 1              # 候选正式评估前快速试跑的训练题数
repair_rounds = 1            # 每次提案允许的修订轮数，0 表示跳过修订
delta = 0.05                 # 手动指定得分阈值的示例，省略时用基线重复测量自动校准
beta0 = 0.1                  # 允许的基础 token 成本增幅，0.1 表示 10%
beta1 = 40                   # 得分提升时额外放宽成本限制的系数
w_s = 100                    # 候选排序的得分收益权重
w_c = 15                     # 候选排序的成本惩罚权重
w_n = 0.5                    # 候选排序的新颖性权重
timeout_seconds = 1800       # 算法沙箱的超时秒数，业务和模型各自设置超时
```

## 并发、验收和调试

需要并发时在已有 `[budget]` 表添加 `max_parallel_trials = 2`，默认串行。先核对业务并发限制。[运行手册](runbook.md#预算与并发)说明预算和验收规则。

```toml
[validation]
repeats = 3                    # 验证和验收时每个版本每题重复次数，默认 1
# min_correct_delta = 2        # 二元评分下答对次数的最小变化量
# trial_score_delta = 0.1      # 连续评分的最小分差，两个阈值只能选一个

[baseline]
tag = "v1"                     # Workflow 须指定 tag 或 commit。独立固定题包可省略
# commit = "完整 Git SHA"       # 与 tag 二选一

[capture]
optimizer_debug = false        # 保存反思请求及响应，可能含敏感数据
# optimizer_exports = ["frontier", "edit-history"]  # RRSI 默认保存的产物
```
