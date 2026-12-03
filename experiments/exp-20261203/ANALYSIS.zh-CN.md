# 实验 exp-20261203 分析交接文档(闭环首次真实运转,3 轮迭代仍选 v0)

- 日期:2026-12-03(当天实验当天记录)
- 仓库分支:`experiment/exp-20261203`(记录分支;代码基线为 main `1286f67`,仅带一个本地一词补丁,见 `local-code-diff.patch`)
- 实验配置:`configs/experiments/smoke-dataclaw-30.toml`(与 exp-20261202 相同的 30 题冻结子集,train 20 + test 10,seed 42)
- run:`exp-20261203042348-153214d8`,CLI 直跑,04:23–07:59 UTC(约 3.5 小时),预算 135/1000(基线 40 复用 + 新建 95)
- 基线复用:12/02 run A 的 `bootstrap_event.json`,`HAI_BASELINE_REUSE_POLICY=harness_only`(两处 runtime 文件因外部 `494faee` 监控改造变动,任务适配器未变,复用记录见 `baseline/reuse.json`)
- 环境:`REQUEST_BUDGET_S=1200`、`INTELLIGENT_TIMEOUT_S=2400`(沿用既往结论);模型 glm-5.3 / kimi-k3.1-pro

## 1. 启动排障记录(前 4 次尝试,供复现参考)

| 尝试 | 死因 | 损耗 |
|---|---|---|
| 1 | 后台 shell cwd 不在仓库,相对路径读不到配置 | 0 |
| 2 | `smoke-dataclaw-30.toml` 只提交在 `experiment/exp-20261202` 分支,切回 main 时被 checkout 掉 | 0 |
| 3 | **`behavior_preflight.py:167` 缺 `.resolve()`——E30 同款软链 bug 的漏网模块**(外部 `73c723b` 只修了 `diagnostics.py`)。该 run 死于 iteration-01 behavior 评审,但**已证明新门放行了首个候选并完成 channel preflight**,证据见 `evidence/9be89b1e/` | 22 creations |
| 4 | 启动 2 分钟后人工终止:系统 `python3` 无 `tomllib`,`env $(python3 -c ...)` 静默失败,实际跑在默认环境(总预算 200 而非 1000、请求预算 420s 而非 1200s) | ~0 |

操作教训:① 切分支前注意被跟踪的实验配置会被带走;② 环境变量注入必须用 venv 内 python(有 tomllib)并在事后核对 `creation_budget.json` 的 `total`;③ E30 的修复模式(受信任入口 resolve)应全模块统一,`behavior_preflight.py` 是漏网的第一个,不排除还有。

## 2. 与 exp-20261202 的本质区别:闭环真实运转了

12/02 run B:0 轮迭代,候选在两道门全部折戟,`iteration_history` 为空。
本次:**3 轮完整迭代**,每轮走完"候选物化 → channel preflight → behavior preflight → screen rollout → fresh-seed 确认 rollout → 归因评审",`rollout_evidence` 下留有 candidate-01/02/03 三个完整版本,`CURRENT_HEAD` 最终回到 v0。诊断外环也实际运转(3 个诊断 job,queue 见 `diagnostics-queue.json`)。

## 3. 三轮迭代的完整判决

| 轮 | 候选(均为 v0 基础上的 harness 改动) | 确认轮成绩 | 判决 | 评审理由(原文摘录见 final-submission) |
|---|---|---|---|---|
| 1 | `adjustment-01-candidate-two-company-label-check`(instructions_rules:双公司对比答案须写获胜方全名) | pass_at_1 **0.8→0.9**,mean_reward 0.9,零基础设施失败 | **revise_delta** | "改进不可归因:v0 的 medium047 参照轨迹本来就做了全名书写;easy069/medium002 的增益在指令目标范围之外" |
| 2 | `reusable-policy-counts-...`(skills 通道) | —(1 trial 即止) | **channel_preflight_failed** | "skill discovery description absent from request"——声称修改的通道未出现在请求证据里,preflight 直接拦截(见 `preflight-iteration-02-failed.json`) |
| 3 | `reusable-industry-metrics-part-01-two-company-winner-label` | pass_at_1 0.9 / pass_at_2 1.0 | **reject_delta** | "行为确实变了(两次 trial 都写全名而非 `Finance`),但 medium047 仍 1/2,无可归因的通过增益" |

最终 `submit_baseline` / v0,22 条经验处置全部 deferred(理由同 12/02:"diagnosis/behavior quality or incomplete recovery plan")。

## 4. 归因与外部修复效果的对应关系

- **A19(诊断×goal gate 契约)生效**:本次诊断出口不再产出会被 goal gate 一票否决的 ready 候选;iteration-03 分区 5 eligible / 11 deferred,deferred 理由一致且有据。
- **A18(成功轨迹候选迁移)生效**:iteration-01 的候选即来自 adjustment(失败对齐)侧并成功进入 rollout——12/02 的"两门合取恒空"没有复现。
- **E22/E23(analyzer 分组隔离)生效**:全程无 analyzer 零候选 fatal(12/02 run A 的第一死因)。
- **channel preflight 门生效**:iteration-02 的"通道未落地"候选只烧了 1 个 trial 就被踢出,不再空烧整轮 rollout。

**新的主要瓶颈(建议外部下一版关注)**:
1. **候选假设空间过窄且自我重复**:三轮候选全部围绕 medium047 的"双公司标签书写"打转,而 medium047 基线 1/2 混合、失败 trial 的真实死因未必是标签序列化;analyzer/诊断在反复开采同一口不出水的井。iteration-03 仍有 11 个候选被 goal gate 推迟——其中是否有失败对齐但被要求过严的,值得复核。
2. **归因评审的否决标准**:iteration-01 "0.8→0.9 但不归因"与 iteration-3 "行为改变但无通过增益"的判罚本身有据,但两轮候选的实际行为都发生了可见变化——若 v0 参照轨迹"本来就做对了"的判定依赖有限 trial 采样,归因结论可能偏保守。建议外部评估归因评审对采样波动的鲁棒性。
3. **E30 漏网模块**:`behavior_preflight.py` 的 `run_root` 未 resolve(本次本地补丁快照见 `local-code-diff.patch`),建议与其余进化模块统一,并系统排查同类入口。

## 5. 待外部核查点

- **有文件直接证据**:final-submission(含三轮完整评审理由)、三个 candidate 版本目录、channel/behavior preflight 报告、复用记录、时间线、job 汇总(均在 `evidence/153214d8/`);behavior_preflight 崩溃栈(`evidence/9be89b1e/behavior-preflight-crash.log`,其中 `evidence/9be89b1e/controller_state.json` 记录了崩溃前已到 `iteration-01_channel_preflight_complete`,可独立确认新门放行候选)。
- **本机推断**:第 4 节"E30 漏网"结论来自崩溃栈与代码比对;第 4 节瓶颈 1/2 是对评审理由的解读,非代码级结论。
- **未取得**:test 10 题分数(同 12/02,提交基线即结束,无 TEST 阶段分数落盘)。

## 6. 证据清单

```
experiments/exp-20261203/
├── ANALYSIS.zh-CN.md                  # 本文档
├── local-code-diff.patch              # 本地一词补丁(behavior_preflight.py resolve,未提交)
└── evidence/
    ├── 153214d8/                      # 正式 run(04:23,finalized/v0)
    │   ├── final-submission.json      # 3 轮迭代完整判决与理由
    │   ├── controller_state.json      # 终态
    │   ├── reuse.json                 # 基线 harness_only 复用记录
    │   ├── iteration-0{1,2,3}-objective-dispositions.json  # 各轮 goal gate 分区
    │   ├── preflight-iteration-02-failed.json  # 通道未落地被拦截的证据
    │   ├── diagnostics-queue.json     # 诊断外环运转记录
    │   ├── timeline.txt               # 阶段时间线
    │   └── creation-budget-jobs.txt   # 95 个 creation 的 job 汇总
    └── 9be89b1e/                      # 第 3 次尝试(behavior_preflight 崩溃 run)
        ├── controller_state.json      # 崩溃前已过 channel preflight(新门放行候选的证据)
        └── behavior-preflight-crash.log  # OpenCode workspace 越界崩溃栈
```

原始 run 目录在本机 `runs/train/exp-20261203{033902-9be89b1e,042348-153214d8}/`。
