# 实验运行手册

首次接入按[内网服务器 CLI 操作指南](server-first-run.md)安装 `rsi` 并配置服务。下文假设使用示例配置，在项目根目录执行命令。

[预算](#预算与并发) · [日志](#实时进度和退出状态) · [验收](#验收与归档检查) · [排障](#报错怎么读) · [发布与回滚](#git-仓库与版本规则)

## 登记 Benchmark

日常直接执行 `rsi run`。首次使用会按登记来源导入缺少的版本，下列命令仅用于提前准备或检查。

在[平台配置](../../configs/platform.example.toml)的 `[[benchmark]]` 中登记 `name` 和 `ref`。`path` 读取目录，`url` 访问导出接口，两者只能选一个。可用 `expected_package_digest` 固定摘要。[远程题包与评分](server-first-run.md#远程题包)

```sh
rsi benchmark import --ref payable
rsi benchmark show invoice-payable v2
```

命中 `<state_dir>/benchmarks.sqlite3` 时仍校验配置的来源字段，直接复用快照，不重新读取目录或导出服务。更改题目或评分规则须登记新版本。无平台配置时可用 `RSI_BENCHMARK_REGISTRY` 指定独立题包库。[快照与评分契约](data-contracts.md#benchmark-快照与评分)

## 登记、预检与运行

日常执行 `rsi run` 即可完成预检和实验。常用设置见[组件与技能模式](server-first-run.md#实验配置-configsexperimenttoml)，按资源 ID 授权或调算法时看[实验配置参考](experiment.md)。需要审批预检锁时按以下步骤操作。

```sh
EXP=configs/experiment.toml
RUN=.rsi/runs/pilot-01
rsi preflight "$EXP" --write-lock .rsi/pilot.lock.json
rsi run --lock .rsi/pilot.lock.json --run-id pilot-01
```

1. 默认基线取业务 `active_harness.git_commit`。首次部署前可显式选 `[baseline].tag` 或 `commit`。初始仓库按[接入规范](../external/harness-repository-handoff.md)准备。
2. 核对 `selection` 的资源与可写范围。`components` 只选已有资源，空列表或任一类别不可用都会报错。精确指定数组元素时把 `discover` 的 `baseline_digest` 放在实验 TOML 顶层，基线变化后重新核对下标。
3. 检查 `trial_budget`、业务版本、验收分集和镜像。启动消息按实际 JSON 编码必须小于 4 MiB，超限时缩小目标或输入。批量反馈可分行，单条仍受限。
4. 使用 `--lock` 时，若配置、平台构建或运行条件改变，需重新生成并审批锁。省略 `--run-id` 时自动生成唯一 ID，手动指定时每轮换新值。指定 `--output` 时，运行目录为该路径下的 `<run-id>/`，相应调整 `RUN`。

## 预算与并发

在实验文件里设置 `[budget]`、`[validation]` 和算法专属的 `[parameters]`。旧平台配置中的 `defaults.budget` 和 `defaults.validation` 仍有效，实验按字段覆盖。未指定时总请求上限 100、反思上限 20、并发和验收次数均为 1。

| 设置 | 影响 |
| --- | --- |
| `budget.max_trials` | 总请求预算。预检分为搜索 `search`、额外重试 `retries`、独立验收 `acceptance`。验收预留 `2 × 验收题数 × validation.repeats`。 |
| `budget.max_parallel_trials` | 同一批并行题数。首轮可设为 1。发生致命错误后停止新试跑和额外重试，等待在途请求收尾。 |
| `budget.max_proposals` | 反思模型调用上限。实际入选候选数看 `evaluated_candidates`。 |
| `parameters.timeout_seconds` | 算法沙箱运行时限。业务请求、评分和模型网关分别配置超时。 |

同一请求的网络重发复用请求 ID。重复验证时，同一候选、题号和公开输入共享缓存，命中不扣预算。训练题保留重复采样。

### GEPA 0.1.4 的配置项

[GEPA 参数](experiment.md#gepa-v1)中的 `reflection_minibatch_size` 控制每次反思抽取的训练题数量，默认 3。`seed` 控制算法采样。业务模型的随机性由业务端控制。GEPA 可提前淘汰候选，预算上限不等于实际执行次数。

`skills = "new"` 或 `"both"` 时，`skill_slots` 是新增上限，默认 1。OpenCode 按序预留 `skills/rsi-skill-1/SKILL.md` 等未占用路径，基线不变。GEPA 用生成正文的首行提取用途，RRSI 生成完整技能文件。候选可能只用部分槽位，也可能都不用。

## RRSI v1

从 [RRSI 目录](../../configs/experiments/rrsi/) 选择匹配业务版本的模板，运行时会自动准备源码并通过 Docker 缓存构建镜像。以下仅供运维在构建机提前制备镜像。

```sh
docker build -t rsi-rrsi-worker:v1 backend/rsi_platform/integrations/optimizers/plugins/rrsi
docker image inspect rsi-rrsi-worker:v1 --format '{{.Id}}'
```

把完整镜像 ID 填入 `[[artifact]]` 的 `sandbox_image`，同时指定 `ref = "rrsi@v1"`。离线时还需预置对应版本的 `source_archive`。

- `T` 为轮数，`m` 为每轮候选数，`k` 为每题试跑次数，`b_min` 和 `b_max` 限制单候选机制数。默认从基线重复测量估计 `delta`。
- 业务须返回真实 token 用量。搜索只使用 `train`。原生选优和编辑历史保存在 `optimizer/native/frontier.json` 和 `edit-history.jsonl`。
- `replace_native_resource` 限定已有资源，`create_native_file` 预留精确路径，`delete_native_file` 允许更新或删除。Agent 步数为正整数，可用 `choices` 限定。

## 实时进度和退出状态

`run` 和 `replay` 把进度写入 stderr。`rsi run` 在交互终端显示结果摘要，使用 `--json`、管道或重定向时向 stdout 输出 JSON。`replay` 始终输出 JSON。`--quiet` 只保留 JSON、错误和 `run.log`。在另一个终端将 `RUN` 设为启动时打印的 `directory`。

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
- `diagnostic.json` 保留异常类型、失败步骤和代码位置。缺少常规字段时 CLI 显示字段名。需要完整栈时在受控环境设置 `RSI_DEBUG=1`。转发材料前检查 Trace、评分文件和调试输出。
- **索引损坏**。修复存储或权限后执行 `rsi reindex "$RUN"`。它只重建索引，保留验收结论。Trace、附件或评分文件缺失或被修改时先恢复可信原件，没有备份就重新验收。
- **强杀或断电**。`reindex` 只接受带锁摘要的终态实验。`searching`、`validating` 可能仍在执行。先查进程和远端任务，确认终止后保留原目录并换 ID 重跑。不能断点续跑或手改状态冒充完成。
- **历史实验**。复用 `val` 的旧报告只核对引用的评分，独立验收严格核对全部 `acceptance` 记录。原本没有 `archive_state` 的状态文件保持不变。旧账本无法追补从未记录的文件摘要。

## 版本记录

`experiment.lock.json` 记录业务上报的代码、数据与模型版本，另含基线 SHA、Runtime 制品、算法源码、镜像、题包、评分器和预算。未上报的业务版本无法核对。按 `request_id` 在 `ledger.sqlite3` 和 `artifact-index.json` 查找 `traces/`、`artifacts/` 和 `grades/`。需要反思和批次记录时显式开启 `[capture].optimizer_debug`。

## Git 仓库与版本规则

`run` 在本地归档后结束。只有人工执行 `publish` 才会推送远端 Harness 工作分支和新 Tag。以下命令中的 `RUN` 取自实验日志的 `directory`，`EXP` 为对应的实验配置。

一个业务对应一个仓库。`main` 只存模板。业务和平台共用工作分支，默认 `work`。并行维护时在平台对应槽位设置 `branch = "opencode-2"`，为这套 Harness 分配独立 ID。首次发布前，业务需要先推送工作分支。实验锁固定目标分支和仓库，发布时以原锁为准。

业务随时可以提交，定版再打 Tag。平台按业务上报的 SHA 或显式指定的 Tag、SHA 取基线。业务上报 `active_harness.dirty = true` 时先处理本地修改。实验候选保存在本轮 `harness.git`。人工确认验收结果后，用全仓库下一个编号发布。下面假设最新 Tag 为 `v1`。

```sh
rsi publish "$RUN" --version v2 --message "计算应付金额时扣除发票调整额"
rsi replay "$EXP" "$RUN/harness-bundle.json" --git-ref refs/tags/v2
```

省略 `--message` 时根据改动路径生成标题。平台用 `RSI Platform` 提交，附上 `RSI-Run`。发布时自动更新 `harness.json` 的 `experiment`，完整报告和日志保留在实验目录。首次使用新版清单前，先升级读取清单的 RSI 接收器。新版可读取没有摘要的旧 Tag。

`targets` 列出授权范围，实际改动查看 Git diff。`candidate_commit` 指向本轮本地 `harness.git` 里的候选。接收器会将摘要与附注 Tag 的验收记录核对。请在托管端保护已有 Tag，并限制发布权限。Git 作者名和附注本身不能证明提交人的身份。

发布核对报告、账本和归档，要求远端分支头等于基线 SHA，再原子推送工作分支和新 Tag。分支已变化时保留原实验，在新基线上重新试验。Tag 已占用时先检查对应提交，同一份已发布结果可幂等重试。业务提交的普通 Tag 可作基线，正式接收器只接受已验收的发布。回放候选时可用 `--git-commit <完整 SHA>`。回放会发起真实业务请求。

业务端设置 `BUSINESS_RSI_REPOSITORY` 和 `BUSINESS_RSI_HARNESS_VERSION=v2` 后重启。[接收器](../../backend/rsi_platform/receiver/release.py)核验身份、制品和完整文件树。回滚时切换至旧的已验收 Tag 并重启，工作分支保持不变。

迁移旧仓库时先从当前基线创建并推送 `work`，再建立短 Tag。旧版含 `business_id` 的清单继续校验该字段。旧基线可用完整 `refs/tags/...` 或 SHA 读取，保留已被历史实验引用的对象。

## FDA 与 NMC 固定题包

将[多业务示例](../../examples/research.platform.example.toml)复制为 `configs/platform.toml` 并填写，已有平台配置时只合并所需登记。按下表选择对应版本的实验模板，在顶层写 `business = "fda"` 或 `business = "nmc"`。复现时将实验预算替换为下列设置，并在 `[validation]` 下补上对应业务的阈值。

```toml
[budget]
max_trials = 400
max_proposals = 60
[validation]
repeats = 3
```

| 业务与 Runtime | 题包 | 评分与阈值 |
| --- | --- | --- |
| `fda` · 1.18.32 | `report` | HTTP，`trial_score_delta = 0.125` |
| `nmc` · 1.18.31 | `claims` | `json_fields`，`min_correct_delta = 2` |
