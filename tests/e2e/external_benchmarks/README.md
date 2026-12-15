# FDABench 报告题包接入

FDAbench-Lite 的报告任务沿用 HarnessLens 中准备好的数据、检索工具和评分器。题包先延用原 15/5 子集，再从原始训练组和留出组各自用固定种子补题。平台通过 `benchmark_id + version` 加载登记版，核对评分器摘要和公开输入，参考报告与 Rubric 保存在评分端。

运行时需要相邻的 `harnesslens` 工作目录及其 FDA 数据和 Python 依赖。以下命令登记 40 道训练题、20 道验证题，并在新版入口用一题验证 Git 基线、报告产生、Trace 归档和 HTTP 评分。

```sh
PYTHONPATH=../harnesslens/.venv/lib/python3.13/site-packages \
  .venv/bin/python tests/e2e/external_benchmarks/fdabench.py \
  --train-count 40 --val-count 20 \
  --source /path/to/gepa.tar.gz \
  --output runs/fdabench-report-smoke --mode smoke
```

`--mode import` 只准备并登记题包。`--mode preflight` 还检查运行配置。`--mode run` 从已登记版本启动 GEPA，提案上限由 `--max-proposals` 指定，搜索时限由 `--search-timeout-seconds` 指定。每次启动使用新的输出目录。

训练使用原始 Rubric 分数。基线和候选对每道验证题各跑三次，将两侧的三个分数各自排序后逐个比较。一个 Rubric 维度的半档对应 0.125 分，达到该分差才计方向。单题净差至少两次才记为提升或退步。整组提升题数大于退步题数即通过。
