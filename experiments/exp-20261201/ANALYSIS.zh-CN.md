# 实验 exp-20261201 双 run 分析交接文档(analyzer 阶段崩溃)

- 日期:2026-12-02
- 仓库分支:`experiment/exp-20261201`(本分支,只记录失败归因与证据;代码修复归外部团队)
- 数据来源:本机 `~/rsi-platform-runs`(run 1)与 `~/rsi-platform-runs-exp2`(run 2);原始轨迹未入库,本目录为裁剪导出
- 目的:检验 `exp-20261130085039` 首轮无净收益后的改善项(诊断外环等)

## 1. 两个并行 run 概要

| 项 | run 1:exp-20261201080918-8567bee9 | run 2:exp-20261201092657-63a1f031 |
|---|---|---|
| 代码版本 | main @ 77a471b(**不含**诊断提交) | origin/main @ 484d941(`Add bounded TRAIN diagnosis...`) |
| checkout | `code/rsi-platform` | `code/rsi-platform-exp2`(独立克隆) |
| 启动/停止 | 12-01 08:09 / 10:24 | 12-01 09:26 / 10:58 |
| 最终状态 | **failed**(returncode 1) | **failed**(returncode 1) |
| 停止位置 | experience 完成后,analyzer(reusable 侧)崩溃 | experience 完成后,analyzer(adjustment 侧)崩溃 |
| 预算 | 208/1000(baseline 162 + created 46) | 187/1000(baseline 162 + created 25) |
| 训练迭代 | **0 轮** | **0 轮** |

两个 run 的 baseline 各 162 trials(81 题 ×2)全部完成、零基础设施失败;experience 阶段均完成并落盘(`controller_state.json` stage=`experience_complete`)。改善逻辑本身**一次都没执行到**——双双死在 analyzer 的工程健壮性上,且都发生在 analysis 模型通道(kimi-k3.1-pro,阿里云 compatible-mode 网关)。

## 2. run 1 根因:malformed_output —— `channel_plan` 空数组

异常链:`RuntimeError: Analyzer reusable failed: malformed_output: Analyzer candidate requires at least one channel plan`(analyzer.py:1577)。

模型原始返回(证据 `evidence/8567bee9/analyzer-response-empty-channel-plan.json`):

```json
{"coverage": {"experience_ids": ["...(11 个证据 ID)..."]},
 "candidates": [{"id": "...", "objective": "Evidence: ...(证据 ID 全写在散文里)...",
                 "channel_plan": [], "validation": {...}}]}
```

- kimi-k3.1-pro 把证据 ID 嵌进 objective 的自然语言,**结构化字段 `channel_plan` 留空**,校验器正确拒绝。
- 带 retry_context 反馈("Cover every reusable experience with adapter-valid candidates")重试 5 轮仍反复出现;个别轮次直接返回 `candidates: []`,个别 retry 的 `api_calls.jsonl` 为 0 行(**重试任务未发出任何请求**,见 `analyzer-jobs-summary.txt`)。
- 同一 run 内有两组 retry-03 曾产出过完整合法的候选(如 industry-benchmarks retry-03:5 个候选各带 1 条 plan),说明不是任务本身不可能,而是**输出格式不稳定、反馈重试收敛性差**。

## 3. run 2 根因:incomplete_trace —— HTTP 200 但零字节流式响应

异常链:`RuntimeError: Analyzer adjustment failed: incomplete_trace: provider request returned no response: TimeoutError: provider response exceeded request budget`。

证据 `evidence/63a1f031/analyzer-apicall-zero-byte-stream.json`:api_calls 记录 `upstream_status=200`,但 `response` 为空对象、无 choices、无 usage——**流建立后一个 token 都没吐**,直到客户端请求预算超时。

- adjustment-03、adjustment-04 两组**各重试 3 次、全部零字节**;同批其他组(01/02、reusable 各组)正常返回 10k~15k tokens 的完整分析(见 `analyzer-jobs-summary.txt`)。
- 即 provider/网关侧流式不稳定,而客户端"请求预算"对零字节流的兜底是硬失败,没有与正常长输出(10k+ tokens,耗时数分钟)区分开。

## 4. 给外部的修复建议(按优先级)

1. **`channel_plan` 空数组兜底**(对应 run 1):两层任选——
   a. 提示词层面:在 schema 说明中给出填好 `channel_plan` 的正例 + 强约束("candidates[].channel_plan 必须非空,每条含 channel_id 与 experience_ids");
   b. 校验器/规范化层面:`canonicalize_analyzer_output` 里当候选有 coverage、objective 提及证据但 `channel_plan` 为空时,从 coverage 合成默认 plan(如 instructions_rules + 全部 coverage ID)再交人工/后续环节确认,而非直接判 malformed。
2. **零字节流的判定与预算**(对应 run 2):对 `upstream_status=200 且无 usage/无 choices` 的情形按可重试的基础设施失败处理(指数退避重试),与"响应过长超时"分开;评估 analysis 模型的请求预算上限是否需要覆盖 kimi 长思考输出。
3. **0 次 API 调用的 retry**(run 1 附带):`analyzer-*-retry-05` 系列 api_calls 为空,重试任务没有真正发请求就被判失败,值得查 opencode 启动/提交路径。

另:run 1 的 telemetry 里 analysis 通道有 10 次 failed_requests(86 次请求中),与上述两类失败吻合;execution 通道(glm-5.3,2502 次请求)仅 3 次失败,**执行侧没有问题**。

## 5. 修复后的补跑方式

按首轮已验证的结论,**不走服务 resume**(train 重放 + review 重生成会冲突覆写)。直接用 CLI 同 run-id 重跑:

```bash
# run 1(在 code/rsi-platform,需先更新到含修复的 main)
/home/zhuhan/venvs/rsi-platform/bin/python run_e2e.py \
  --run-id exp-20261201080918-8567bee9 --cell dataclaw --harness opencode
# run 2(在 code/rsi-platform-exp2,run-id 换成 exp-20261201092657-63a1f031)
```

baseline(162 trials)与 experience 均已落盘且有 trial 缓存,补跑不会重复烧预算(两 run 剩余预算分别 792、813)。

## 6. 本目录证据清单

```
evidence/8567bee9/
  launcher.log                       # 服务侧完整 traceback(malformed_output)
  stage.json / controller_state.json # failed 状态与预算
  telemetry.json                     # 各通道 token 用量与失败请求统计
  analyzer-jobs-summary.txt          # 全部 26 个 analyzer 任务的结果一览
  analyzer-response-empty-channel-plan.json        # 根因样本:channel_plan 空数组
  analyzer-response-malformed-empty-candidates.json # 根因样本:candidates 空列表
evidence/63a1f031/
  launcher.log                       # 服务侧完整 traceback(incomplete_trace 超时)
  stage.json / controller_state.json
  analyzer-jobs-summary.txt          # 全部 15 个 analyzer 任务的结果一览
  analyzer-apicall-zero-byte-stream.json           # 根因样本:200 零字节流(已裁剪请求体)
```
