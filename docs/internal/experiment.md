# 实验配置参考

从 [GEPA](../../configs/experiments/gepa/) 或 [RRSI](../../configs/experiments/rrsi/) 目录按算法版本、Harness 和运行时版本选一份模板，复制为 `configs/experiment.toml`。[服务器指南](server-first-run.md#实验配置-configsexperimenttoml)列出三种技能模式。以下配置按需添加。

简版配置必须明确选择优化范围。`skills` 控制技能，`components` 可同时选择提示词等其他组件。`components = ["skills"]` 等同于 `skills = "existing"`，不要重复设置。旧文件显式写了 `schema = "rsi.experiment.v1"` 且未指定范围时，仍会自动选择全部兼容资源。

## 选择业务和版本

这些字段写在第一个 `[表名]` 之前。模板已有的字段直接改值。只有一项或已有默认值时可省略。`optimizer` 仍需指定，可写短名或 `gepa@v1` 等固定版本。实验格式默认 `rsi.experiment.v1`。

```toml
business = "invoice"                  # 平台登记的业务短名
slot = "invoice"                      # 业务的 Harness 加载槽位
benchmark = "payable"                 # 覆盖业务默认题包
worker = "reflection"                 # 反思模型短名
expected_runtime = "opencode@1.18.32" # 校验业务实际版本，不负责切换版本
```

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
tag = "v1"                     # 指定 Git 标签，默认跟随业务当前提交
# commit = "完整 Git SHA"       # 与 tag 二选一

[capture]
optimizer_debug = false        # 保存反思请求及响应，可能含敏感数据
# optimizer_exports = ["frontier", "edit-history"]  # RRSI 默认保存的产物
```
