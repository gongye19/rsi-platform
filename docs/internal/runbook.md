# 实验运行手册

首次接入按[快速上手](../quickstart.md)配置服务。本页用于日常操作。下文假设使用示例配置，在已激活的项目虚拟环境中执行 `rsi`，也可加 `uv run` 前缀。

[预算](#预算与并发) · [日志](#实时进度和退出状态) · [验收](#验收与归档检查) · [排障](#报错怎么读) · [发布与回滚](#git-仓库与版本规则)

## 登记 Benchmark

在 [平台配置](../../configs/platform.example.toml) 的 `benchmarks."<id>@<version>".source` 设置 `directory@v1` 和 `path`，或 `http-export@v1` 和 `base_url`。凭据使用 `token_env`。题包可用 `expected_package_digest` 固定摘要。仅 HTTP 评分需要在同一登记下填写 `.grader`，适配器为 `http@v1`。

```sh
rsi benchmark import --ref invoice-payable@v2
rsi benchmark show invoice-payable v2
```

导入后按固定版本从 `<state_dir>/benchmarks.sqlite3` 读取。更改题目或评分规则时登记新版本。无平台配置时可用 `RSI_BENCHMARK_REGISTRY` 指定独立题包库。[快照与评分契约](data-contracts.md#benchmark-快照与评分)

## 登记、预检与运行

```sh
EXP=experiments/invoice-gepa.toml
RUN=.rsi/runs/pilot-01
rsi discover "$EXP"
rsi preflight "$EXP" --write-lock experiments/pilot.lock.json
rsi run --lock experiments/pilot.lock.json --run-id pilot-01
```

1. 默认基线取业务 `active_harness.git_commit`。首次部署前可显式选 `[baseline].tag` 或 `commit`。初始仓库按[接入规范](../external/harness-repository-handoff.md)准备。
2. 核对 `selection` 中的资源、操作和可写范围。显式选择数组元素时把 `discover` 的 `baseline_digest` 放在实验 TOML 顶层、首个表之前。基线改变后重新核对下标。
3. 检查 `trial_budget`、业务版本、验收分集和镜像。启动消息按实际 JSON 编码必须小于 4 MiB，超限时缩小目标或输入。批量反馈可分行，单条仍受限。
4. 配置、平台构建或运行条件改变后重新预检。每次使用新的 `--run-id`。指定 `--output` 时，运行目录为该路径下的 `<run-id>/`，相应调整 `RUN`。

## 预算与并发

| 设置 | 影响 |
| --- | --- |
| `budget.max_trials` | 总请求预算。预检分为搜索 `search`、额外重试 `retries`、独立验收 `acceptance`。验收预留 `2 × 验收题数 × validation.repeats`。 |
| `budget.max_parallel_trials` | 同一批并行题数。首轮可设为 1。发生致命错误后停止新试跑和额外重试，等待在途请求收尾。 |
| `budget.max_proposals` | 反思模型调用上限。实际入选候选数看 `evaluated_candidates`。 |
| `parameters.timeout_seconds` | 算法沙箱运行时限。业务请求、评分和模型网关分别配置超时。 |

同一请求的网络重发复用请求 ID。重复验证时，同一候选、题号和公开输入共享缓存，命中不扣预算。训练题保留重复采样。

### GEPA 0.1.4 的配置项

[GEPA 模板](../../configs/gepa.experiment.example.toml)中的 `reflection_minibatch_size` 控制每次反思抽取的训练题数量，`seed` 控制算法采样。业务模型的随机性由业务端控制。GEPA 可提前淘汰候选，预算上限不等于实际执行次数。

## RRSI v1

```sh
docker build -f deploy/optimizer-worker/rrsi.Dockerfile -t rsi-rrsi-worker:v1 deploy/optimizer-worker
docker image inspect rsi-rrsi-worker:v1 --format '{{.Id}}'
```

把完整镜像 ID 填入 `optimizer_artifacts."rrsi@v1".sandbox_image`，再执行 `rsi fetch-optimizer rrsi@v1`。将 [RRSI 模板](../../configs/rrsi.experiment.example.toml)复制成新的实验文件，按上面的预检流程运行。

- `T` 为轮数，`m` 为每轮候选数，`k` 为每题试跑次数，`b_min` 和 `b_max` 限制单候选机制数。默认从基线重复测量估计 `delta`。
- 业务须返回真实 token 用量。搜索只使用 `train`。原生选优和编辑历史保存在 `optimizer/native/frontier.json` 和 `edit-history.jsonl`。
- `replace_native_resource` 限定已有资源，`create_native_file` 预留精确路径，`delete_native_file` 允许更新或删除。Agent 步数为正整数，可用 `choices` 限定。

## 实时进度和退出状态

`run` 和 `replay` 把进度写入 stderr，成功后的 stdout 只输出 JSON。`--quiet` 隐藏终端进度，仍保留错误和 `run.log`。在另一个终端将 `RUN` 设为启动时打印的 `directory`。

```sh
tail -f "$RUN/run.log"
# 查看当前状态
cat "$RUN/state.json"
```

`trial 3/18` 表示已预留第 3 次试跑，上限 18 次。并发时按请求 ID 前缀关联 `collected`、`graded` 或 `failed`。模型调用和 HTTP 重试另有记录。等待外部服务时可能暂时没有新行。

| 退出码 | 处理 |
| --- | --- |
| 0 | 命令正常结束。`no_upgrade` 没有可发布的候选。 |
| 1 | 查看终端错误、`failed_phase` 和 `error`。创建目录前的错误只显示在终端。 |
| 2 | 检查命令参数和 `--help`。 |
| 130 | Ctrl+C 中断。运行期间记录 `interrupted`。远端任务可能仍在执行，核对副作用后再重跑。 |

## 验收与归档检查

发布前查看 `validation-report.json`，同时确认 `state.json` 中 `state=accepted` 和 `archive_state=complete`。

1. **验收集**。优先用 `holdout`，缺省时用 `val`。`validation_runs=independent` 表示重新试跑。`validation_visible_to_search=true` 表示该分集可参与选优，不能据此证明泛化。
2. **判定规则**。默认要求均分提高且逐题无回退。重复次数 `validation.repeats` 默认 1。启用下列任一阈值后按改善题数多于退步题数判定，均分下降也可能通过。
3. **人工审核**。检查 `acceptance_rule`、`regressed_case_ids`、`max_case_score_drop`、关键题和实际成本。`repetitions` 保留每次成绩，外层请求 ID 指向第一次试跑。

| 重复验证阈值，二选一 | 单题判定 |
| --- | --- |
| `min_correct_delta` | 二值评分。答对次数差达到阈值才计提升或退步。 |
| `trial_score_delta` | 连续评分。两侧各自排序后逐位比较，达到分差阈值的净提升或净退步次数须过半。 |

## 报错怎么读

- `business_run_failed` 查业务任务，`benchmark_grading_failed` 查评分器，`activation_rejected` 查候选、回执及 Git 引用。`infrastructure_error` 查网络、Git、Docker 和 `optimizer/author.stderr.log`。
- `diagnostic.json` 保留异常类型和代码位置。缺少常规字段时 CLI 显示字段名。需要完整栈时在受控环境设置 `RSI_DEBUG=1`。转发材料前检查 Trace、评分文件和调试输出。
- **索引损坏**。修复存储或权限后执行 `rsi reindex "$RUN"`。它只重建索引，保留验收结论。Trace、附件或评分文件缺失或被修改时先恢复可信原件，没有备份就重新验收。
- **强杀或断电**。`reindex` 只接受带锁摘要的终态实验。`searching`、`validating` 可能仍在执行。先查进程和远端任务，确认终止后保留原目录并换 ID 重跑。不能断点续跑或手改状态冒充完成。
- **历史实验**。复用 `val` 的旧报告只核对引用的评分，独立验收严格核对全部 `acceptance` 记录。原本没有 `archive_state` 的状态文件保持不变。旧账本无法追补从未记录的文件摘要。

## 版本记录

`experiment.lock.json` 记录业务上报的代码、数据与模型版本，另含基线 SHA、Runtime 制品、算法源码、镜像、题包、评分器和预算。未上报的业务版本无法核对。按 `request_id` 在 `ledger.sqlite3` 和 `artifact-index.json` 查找 `traces/`、`artifacts/` 和 `grades/`。需要反思和批次记录时显式开启 `[capture].optimizer_debug`。

## Git 仓库与版本规则

候选保存在本轮 `harness.git`。发布前将当前线上版本与验收基线及候选做差异检查。若线上已更新，先复验，避免覆盖后续修复。审核通过后执行以下命令。

```sh
rsi publish "$RUN" --version pilot-v1
rsi replay "$EXP" "$RUN/harness-bundle.json" \
  --git-ref refs/tags/harness/invoice-service/invoice/pilot-v1
```

发布按原锁指定的仓库核验报告、账本和归档，原子更新 `releases/<业务>/<harness>` 分支和不可变 tag。按候选回放时将 `--git-ref` 换为 `--git-commit <候选完整 SHA>`。回放会发起真实请求并检查业务地址、连接器、槽位、Benchmark 和评分器登记。环境变更后恢复原登记或另开实验。

业务端设置 `BUSINESS_RSI_REPOSITORY` 和 `BUSINESS_RSI_HARNESS_VERSION=pilot-v1` 后重启。[接收器](../../backend/rsi_platform/receiver/release.py)核验身份、制品和完整文件树。回滚时切换到上一个已验收的 tag 并重启，发布分支保持不变。初始基线 `v0` 仅用于实验，首次上线应保留原部署方式。

## FDA 与 NMC 固定题包

使用[研究平台模板](../../configs/research.platform.example.toml)，按上面的导入命令替换题包引用。下表为复现实验时的原设置，两者均使用 `repeats = 3`。

| 业务与 Runtime | 题包 | 评分与阈值 |
| --- | --- | --- |
| `fda@v1` · 1.18.32 | `fdabench-report@lite-rs-train40-val20-s42` | HTTP，`trial_score_delta = 0.125` |
| `nmc@v1` · 1.18.31 | `nmc-claims-retrieval@train35-val15-json2-339f1b02e2c5` | `json_fields`，`min_correct_delta = 2` |
