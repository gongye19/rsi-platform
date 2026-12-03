# 实验 exp-20261202 分析交接文档(全链路跑通但 0 轮迭代交基线)

- 日期:2026-12-03(记录 2026-12-02 实验)
- 时区说明:实验服务器为 UTC,本文所有文件时间戳均为 UTC;北京时间 = UTC+8(run A 15:46–17:23 启停,run B 17:25–18:19 启停,均为 12-02 傍晚)
- 仓库分支:`experiment/exp-20261202`(本分支,只记录实验过程与归因;代码修复归外部团队)
- 实验配置:`configs/experiments/smoke-dataclaw-30.toml`(随本提交入库)——dataclawbench-116 冻结子集,train 20 题 + test 10 题,seed 42,创建预算 1000
- 本地未提交补丁:`local-code-diff.patch`(`diagnostics.py` 的 `run_root` 需 `resolve()`,否则 runs 软链下 adapter 会误判路径越界)——**本次实验在该补丁之下执行**
- 模型:execution=glm-5.3,analysis=kimi-k3.1-pro(均为阿里云 compatible-mode 网关)

## 1. 当日两个 run 概要

| 项 | run A:exp-20261202074618-32a4859c | run B:exp-20261202092523-e3a19ecd |
|---|---|---|
| 启动方式 | 经服务调度 | **CLI 直跑新 run-id** |
| 启动/停止(UTC) | 12-02 07:46 / 09:23 | 12-02 09:25 / 10:19 |
| 最终状态 | 停在 `diagnosis_started`,无诊断产物,**被放弃** | `finalized`,decision=`submit_baseline`,selected=v0 |
| 预算消耗 | 71/1000(baseline 40 + created 31) | 61/1000(baseline 40 + created 21) |
| 训练迭代 | 0 轮 | **0 轮** |

run A 的经过(死亡链已完整定位,证据见 `evidence/32a4859c/`,含服务 DB 记录、attempt-1.log 与三次 CLI 补跑日志):

1. **服务 attempt-1**(07:46–08:39):analyzer reusable 返回零候选,fatal 于 `RuntimeError: Analyzer reusable failed: malformed_output: Reusable Analyzer requires at least one candidate`(analyzer.py:977,与 12/01 根因同类)。analyzer 首轮产物被隔离到 `analyzer.poisoned-backup/`,服务 DB 记 state=failed。
2. **CLI 补跑 #1**(~09:14):撞 `analysis group input differs from frozen receipt`——analyzer 收据把旧 discovery 记进输入指纹(即 12/01 记录的"补跑第二坑")。
3. **CLI 补跑 #2**(09:16–09:20):analyzer 重试成功(5 组 12 个候选),但 **diagnosis 阶段死于 `ValueError: OpenCode workspace is outside its configured root`(opencode_runtime.py:499)——正是 E30 软链缺陷本尊,当场杀死了这次 run**;`controller_state.json` 停在 `diagnosis_started` 即源于此。
4. **CLI 补跑 #3**(09:23):为修 E30 打了本地一词补丁(`diagnostics.py` resolve),源码指纹随之变化,死于 `workflow source differs from the source that created this run`(防护按设计工作,勿手改指纹)→ 放弃 run A,以新 run-id 启动 run B(09:25)。

结论:run A 不是"原因不明的停止"——是 analyzer 零候选、frozen receipt、E30 软链、源码指纹四道墙依次撞死;**E30 在本 run 是实际致死缺陷而非理论问题**。本文初版"怀疑与服务调度有关"的猜测错误,已更正。

## 2. run B 全链路时间线(证据:`evidence/e3a19ecd/timeline.txt`、`creation-budget-jobs.txt`;时间均为 UTC)

- 09:25 启动;基线 trial 缓存生效(`baseline_used=40`,无重放,与既往结论一致)
- 09:34 discovery 完成;09:42–09:50 analyzer 8 组 job 全部 completed(kimi-k3.1-pro,每组 2–5 分钟,无失败重试)
- 09:50 experience 汇编落盘;09:50–10:19 三个 diagnostic job 串行执行完毕
- **10:19:15** 最后一个诊断落地;**10:19:16 同一秒内**完成:iteration-01 候选分区(goal gate)→ 判定无可晋级候选 → 终判 `submit_baseline` → 写出 `final.json` 与 `finalized` checkpoint

没有启动任何 `main-agent-iteration-*` intelligent job,没有 candidate rollout,`rollout_evidence/.../versions_percell/dataclaw/` 下只有 v0。全程无异常中断。

## 3. 核心结论:submit_baseline 的机制链

**run B 是设计内的正常结束,不是 bug 崩溃。**但演化空转(0 轮迭代),机制链如下,每步均可从证据复算:

1. **基线 TRAIN 判定**(20 题 40 trial,`experience/baseline_source_index.json`):**14 pass / 5 fail / 1 mixed,29/40 trial 通过**。失败:`medium036`、`medium021`、`medium050`、`medium052`、`medium058`;mixed:`medium047`。(见 `candidate-failure-alignment.txt`;外部复核指出本文初版误写 15 pass,已更正)
2. **goal gate**(`harnesslens/evolution/candidate_goal.py`,`HAI_CANDIDATE_OBJECTIVE_GATE` 默认 on):只放行 `objective_type=score_recovery` 且 recovery_plan 三字段齐全的候选;`behavior_quality`/`diagnostic` 一律 deferred(理由即 dispositions 里的 "no task-success recovery mechanism declared")。
3. **headroom gate**(`harnesslens/evolution/main_agent.py:2125 promotion_headroom_portfolio`):只放行证据 profile 含失败/混合任务、或声明了转化任务、或有既往恢复证据的候选。
4. **本次 analyzer 输出在两门上的交集为空**(见 `candidate-failure-alignment.txt` 全表):
   - 12 个 `score_recovery`(通过 goal gate 的 eligible)候选,引用的经验**全部来自 pass 任务**→ headroom 全灭;
   - 引用了失败/混合任务经验的 3 个候选(2 个 `behavior_quality` 对准 medium047,1 个 `diagnostic` 对准 medium052)**全部被 goal gate deferred**。
5. **诊断外环 ready 候选同样死在 goal gate(模块间语义矛盾)**:诊断返回 ready 的 `diagnostic-594750d7fa5ae65d` 带着对准失败任务的 `_conversion_task_ids` 进入候选池(diagnostics.py:222-234 明确为其声明了转化任务),按 headroom 门标准它**本可晋级**;但其类型标签为 `diagnostic`,而 goal gate 在 headroom **之前**执行且只放行 `score_recovery` → 它在到达 headroom 前就被 deferred(见 `iteration-01-objective-dispositions.json` deferred 列表)。即:诊断模块的语义是 ready = "值得独立 TRAIN 验证",主控 goal gate 的语义是 diagnostic 类型 = "不许进 rollout"——**诊断外环郑重产出的候选,下游按类型一票否决,承诺的 independent TRAIN validation 从未发生**。两个 blocked 问题也无任何后续处理(每个问题只诊断一次,blocked 即接受判定,无深度复查或升级机制)。
6. 于是 `promotion_headroom_portfolio` 返回空 → `RuntimeError("Analyzer portfolio has no unattempted candidate")`(main_agent.py:1293)→ controller.py:355 按**设计内的** except 分支 break → `publish_selected(v0)`(main_agent.py:2014)。

一句话:**analyzer 从失败经验里产出的是 diagnostic/behavior_quality 假设,从 pass 经验里产出 score_recovery 假设——恰好没有一个候选既声明恢复机制又对准失败任务。**

## 4. 与 11/30 首轮归因的对照

`exp-20261130085039` 的 ANALYSIS 归因里"严格门误杀候选"在本次以更精确的形态复现:不是某个门单方面过严,而是 **goal gate(score_recovery 声明)与 headroom gate(失败对齐)的合取条件在 analyzer 输出上恒为空**。analyzer 的候选生成方向(给 pass 经验配恢复机制、给失败经验配诊断假设)与晋级准入的方向正好错开。只要这个错位不修,后续 run 大概率仍会"跑完但 0 轮迭代交基线"。

## 5. 给外部的修复/检查建议(按优先级)

1. **候选生成方向与门的合取错位**(本次核心):任选其一——
   a. analyzer 侧:要求从失败/混合经验产出的候选声明完整 `recovery_plan` 并标 `score_recovery`(目前标成 diagnostic/behavior_quality);
   b. gate 侧:对"失败对齐的 behavior_quality"允许进入 rollout(至少给诊断性 rollout),或对"防回归型 score_recovery"给最小验证 rollout 而非直接全灭;
   c. **诊断与 goal gate 的语义对齐**(第 3 节第 5 条矛盾):diagnostics 判 ready 且带 conversion_task_ids 的候选,不应仅因 `objective_type=diagnostic` 被 goal gate 否决——两侧任改其一(诊断侧产出时补 recovery_plan 标 score_recovery,或 gate 侧放行带转化声明的诊断候选),否则诊断外环形同虚设。
2. **analyzer 空候选毒化偶发仍在**(run A 首轮 `candidates: []`,与 12/01 记录的 malformed/空候选同类):12/01 的修复建议(schema 正例 + 空兜底 + 零请求 retry 排查)仍适用,本次自动隔离重试虽恢复了,但属偶发非根治。
3. **run A 停止原因已定位**(见第 1 节死亡链):服务 attempt 的 analyzer 零候选 fatal + 补跑依次撞 frozen receipt、E30 软链、源码指纹。原"建议补 controller/诊断日志"保留——run 级目录内确实无失败痕迹,全靠 service/jobs 与 local_experiments 的日志才归因成功。
4. 顺带:`HAI_CANDIDATE_OBJECTIVE_GATE` / headroom 组合是否要一个"两门合取为空时降级放行 top-N"的兜底,值得讨论(否则 analyzer 侧不改,门侧不放,闭环永远空转)。

## 6. 待外部核查点(区分"文件证据"与"本机推断")

- **有文件直接证据**:时间线、final.json、experience_dispositions、iteration-01-objective-dispositions(其中 deferred 列表含诊断 ready 候选 `diagnostic-594750d7fa5ae65d`)、基线任务判定表、候选↔失败经验对齐表(均在 `evidence/e3a19ecd/`)。
- **本机推断、请外部复算验证**:第 3 节第 5 步的 `RuntimeError("Analyzer portfolio has no unattempted candidate")` 路径**没有留下日志**,是从代码阅读 + 产物反推的(依据:10:19:16 一秒内完成分区+终判、无 main-agent job、无 rollout,与该 break 路径唯一吻合)。复算方式:对 `analyzer/baseline_reusable.json` 的 16 个候选依次跑 `partition_goal_portfolio` → `promotion_headroom_portfolio`,验证交集为空。
- **已补齐**(2026-12-03,响应外部复核请求):run A 停止原因——服务 DB 记录 + attempt-1.log + 三次 CLI 补跑日志已导出(见第 1 节死亡链与 `evidence/32a4859c/`);run B ready 诊断(`diagnostic-594750d7fa5ae65d`)的完整 findings 与 recovery brief 已导出(见 `evidence/e3a19ecd/diagnostic-594750d7fa5ae65d.json`)。该候选 `objective_type=diagnostic` 且无 recovery_plan(objective 明言"expose or rule out...without prescribing a replacement count or winner")——在新 A19 规则(ready 须为 score_recovery + 完整恢复方案)下,这个结论将改判 blocked;可供外部判断修复对本次 run 的实际影响。
- **未取得**:test 10 题的分数——提交基线后未见 TEST 阶段分数落盘,`final.json` 不含分数字段。如需基线 test 分数,需要单独跑评测。

## 7. 证据清单

```
experiments/exp-20261202/
├── ANALYSIS.zh-CN.md                     # 本文档
├── local-code-diff.patch                 # 本地未提交补丁(diagnostics.py resolve 软链)
├── ../../configs/experiments/smoke-dataclaw-30.toml   # 本次实验配置(随本提交入库)
└── evidence/
    ├── e3a19ecd/                         # run B(09:25,finalized)
    │   ├── controller_state.json         # 最终 stage=finalized
    │   ├── final.json                    # submit_baseline / v0 / budget 61
    │   ├── dataset_selection.json        # 30 题冻结子集
    │   ├── experience_dispositions.json  # 全部未晋级的原因记录
    │   ├── iteration-01-objective-dispositions.json  # goal gate 分区结果
    │   ├── diagnostics-queue.json        # 3 个诊断问题状态
    │   ├── timeline.txt                  # 按 mtime 重建的秒级时间线
    │   ├── creation-budget-jobs.txt      # 21 个 intelligent job 汇总
    │   ├── candidate-failure-alignment.txt  # 基线判定 + 候选↔失败经验对齐(核心证据)
    │   └── diagnostic-594750d7fa5ae65d.json  # ready 诊断完整 findings/recovery brief
    └── 32a4859c/                         # run A(07:46,被放弃)
        ├── controller_state.json         # stage=diagnosis_started
        ├── analyzer-poisoned-and-retry.txt  # 空候选毒化隔离 + 重试恢复记录
        ├── service-attempt-failure.txt   # 服务 DB 记录 + attempt-1 尾部(零候选 fatal)
        ├── attempt-1.log                 # 服务调度 attempt 完整日志
        ├── train.log                     # CLI 补跑 #3:workflow source differs(本地补丁改指纹)
        ├── train.log.1                   # CLI 补跑 #1:frozen receipt 不匹配
        └── train.log.2                   # CLI 补跑 #2:OpenCode workspace 越界(E30 本尊)
```

原始 run 目录在本机 `runs/train/exp-20261202{074618-32a4859c,092523-e3a19ecd}/`(软链至 `~/rsi-platform-runs`),需要更完整产物可再导出。
