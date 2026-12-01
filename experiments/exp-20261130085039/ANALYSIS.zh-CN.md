# 实验 exp-20261130085039 分析交接文档

- 日期:2026-12-01
- 仓库分支:`experiment/exp-20261130085039`(本分支,记录与结论;代码改动请在外部分析后另行提交)
- 数据来源:`/home/zhuhan/rsi-platform-runs`(本机,47G 原始轨迹未入库,本目录为裁剪导出)

## 1. 实验概要

| 项 | 值 |
|---|---|
| benchmark | dataclaw(dataclawbench-116) |
| 模型 | 执行 zai/glm-5.3(thinking),分析 zai/kimi-k3.1-pro,阿里云 compatible-mode 网关 |
| 数据划分 | TRAIN 81 题 ×2 / TEST 35 题 ×2(seed 42,冻结) |
| 预算 | 会话创建预算 800,实用 771 |
| 迭代 | 14 轮;champion 链 v0 → candidate-02 → candidate-07 |
| 执行环境 | opencode 1.18.32,原生 dataclaw 工具(`python source/dataclaw.py`) |

**重要前提:实验带着未提交的本地代码补丁运行**(`local-code-diff.patch`,阿里云
429 `throttling.resourceexhausted` 归入可重试 + baseline 语义指纹等价声明)。
workflow_fingerprint 曾因此手工备份(`train/workflow_fingerprint.json.bak-fixed429`)。
外部分析代码时请注意工作区与 08473f4 的差异即为该补丁。

## 2. 结果

| 指标 | TRAIN baseline | TEST baseline | TEST candidate-07 |
|---|---|---|---|
| pass@1 | 0.383 (62/162) | 0.371 (26/70) | **0.357 (25/70)** |
| pass@2 | 0.420 | 0.400 | 0.371 |

**结论:优化无净收益**(candidate 略低于 baseline,差异在噪声量级)。

candidate-07 相对 v0 的全部改动(仅 instructions_rules 组件):
`train/rollout_evidence/.../candidate-07/harness/opencode/workspace.json`
= 两个 instruction 文件(company-identity-recovery、registration-location-answer)
+ `opencode.json` 注册。

逐题差异(共 3 题变化):medium056 [1,1]→[0,0](截断,见 §3.1);
easy007 [0,1]→[1,1];easy075 [0,1]→[1,0]。

## 3. 归因(按证据强度)

### 3.1 失败结构:主体是"答错",不是"没产出"

`stats.json`(确定性统计,全部 140 个 trial):

| arm | 失败 | 答错 | 没产出答案 | 全部为 length 截断 |
|---|---|---|---|---|
| baseline | 44 | 41 | 3 | 3 |
| candidate | 45 | 40 | 5 | 5 |

没产出的全部是最后一步 `step_finish reason=length`(glm-5.3 单次补全上限
8192,reasoning 烧尽,答案写不出;`HAI_EXECUTION_MAX_OUTPUT_TOKENS=0` 未配,
走网关默认)。candidate 多出的 2 个截断来自新指令加长推理链(medium056 两次)。

### 3.2 关键证据 medium003:失败主体是语义校准,不是模型能力

candidate 轨迹(本地
`test_candidates/.../trials/cf9776d3.../trial_0000/stdout.jsonl`)的完整链路:
拼音解析公司精确命中 → SQL 查员工数 2367 → SQL 求行业最大 27501(自验
isDelete/去重/二级行业)→ `python -c "print(27501-2367)"` → 写答案 25134 → 判 0。
baseline 用另一种解释算出 65010,同样 0 分。

**算术全部由脚本完成、方法学无懈可击仍判 0**:失败在 agent 与出题人对
"行业最大值"等口径的**语义理解不一致**,而非计算能力。此类失败原则上可被
skill/instructions 修复——前提是编码正确的语义。

### 3.3 优化闭环缺信息通道(核心问题)

- 99 条经验(`train/experience/current.json`)全文无 expected/gold/reference
  答案;analyzer 自己反复标注 "no passing comparison trial... records do not
  establish"(unresolved)却**没有任何机制消费该信号**
- analyzer 输入是经验切片,拿不到总体统计(§3.1 的表)、终止原因分布
- 26 个候选方案(16 reusable + 10 adjustment)中 12 个实测零起色:本质是
  **无 ground truth 情况下凭失败表象猜语义规则**,猜不中

### 3.4 筛选门噪声脆弱(误杀真改进)

it03(reusable-policy-counts-scoped-policy-operand-selection)有可归因正证据:
medium019 1/2→2/2、skill 被调用、无归因回归;但同屏 easy008 出现一条与改动
无关的噪声失败抵消成平局 0.9 vs 0.9,严格提升门(`reject_delta`)拒绝。
it05 死于分析模型 provider 超时直接弃权。

结构:10-trial 筛选集 + "严格大于" + 无显著性概念 + 14 轮贪心单步爬山、不组合。

### 3.5 运维事件(供完整性)

- 11-30 21:47 test_candidate 因 medium061 两次原生执行失败
  ("Empty generated report",第二次 reasoning 截断)耗尽默认 2 次重试而中断
- 12-01 恢复:服务 resume 会重放 train 并重新生成 review(非确定性),
  与缓存决策 parent_version 链冲突且**覆写 main_agent/iteration-01~05-review.json**
  (原内容已丢失);改用 CLI 同 run-id 直跑补齐(`scripts/resume_test_candidate.py`,
  复刻 experiment.py 的 invocation env/argv,trial 级缓存秒过 68/70)
- `.env` 临时加 `HAI_NATIVE_EXECUTION_ATTEMPTS=3` 放行第 3 次尝试

## 4. 改善清单(按性价比)

1. **失败模式统计做成 analyzer 固定输入**:`stats.json` 的生成逻辑(~30 行确定性
   脚本,见本仓库 `experiments/.../stats.json` 生成方式)——截断率、答错/没产出比、
   逐题 reward 表
2. **pass@2 一成一败的同题轨迹成对喂 analyzer**,问"差在哪一步"——唯一合法的
   ground-truth 通道,专修语义类失败(注意:两 trial 全挂的题占多数,对比对稀缺,
   可能需要加 repeat)
3. **元层停止/换策略规则**:连续 3 个提案零起色或 unresolved 占比超阈值 → 停止
   (本轮约在 it04 处停,可省 ~600/800 预算,结论不变)
4. 筛选门改"平局 + 无归因回归即接受";配 `HAI_EXECUTION_MAX_OUTPUT_TOKENS`
   避开 8192 截断

## 5. 未验证事项(诚实边界)

- medium003 是 n=1 深挖;"语义类 vs 真能力类"失败比例需全量 40 条答错轨迹分类
- it03 若被接受后整条链路的 TEST 表现是推演,未实测
- 改善清单 1-4 的改动量与接口兼容性未写代码验证
- easy068(同比变化率比较)未挖,可能确属多步计算能力问题

## 6. 目录说明

```
experiments/exp-20261130085039/
├── ANALYSIS.zh-CN.md     # 本文档
├── stats.json            # 总体统计(改善①样例)
├── local-code-diff.patch # 运行时的本地未提交代码补丁(429 修复)
├── profile.toml          # 实验配置(无密钥)
├── train/                # controller_state/discovery/analyzer/main_agent/
│                         # rollout(逐轮指标)/rollout_evidence(候选版本)/
│                         # submission(final.json)/experience(99 条经验)
├── test/                 # baseline_result.json / candidate_result.json(含逐题)
├── local-experiment/     # stage.json / configuration.json / launcher.log
└── scripts/              # resume_test_candidate.py(中断恢复方式)
```

原始 47G 轨迹(含全部 trial 的 stdout.jsonl/api_calls.jsonl、intelligent_jobs)
留在本机 `/home/zhuhan/rsi-platform-runs`,需要深挖单条轨迹时按
`stats.json` → `per_task` → trials/<hash>/ 路径索取。
