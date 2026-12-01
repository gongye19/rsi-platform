#!/usr/bin/env python3
"""一次性恢复脚本:绕过 train 阶段重放,直接补跑 test_selected(test_candidate)。

背景:resume 会重放 train 全流程,review 由分析模型重新生成(非确定性),
与缓存决策的 parent_version 链冲突而中断;train 成果 submission/final.json 完好。
本脚本严格复刻 harnesslens/service/experiment.py 中 test_selected 阶段的
invocation 环境与 argv,保证 run-id、身份哈希与原 run 完全一致。
# 一次性脚本:仅针对 exp-20261130085039-7df0d172,跑完可删
"""
import sys
from pathlib import Path

# 直接执行本文件时 scripts/ 目录不在包搜索路径,补上仓库根
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harnesslens.service.config import ROOT, invocation, load_profile
from scripts.run_crm_experiment import execute

IDENTITY = "exp-20261130085039-7df0d172"
PROFILE = (
    "/home/zhuhan/rsi-platform-runs/service/profiles/"
    f"{IDENTITY}/profile.toml"
)


def main() -> int:
    profile = load_profile(PROFILE)
    # full_evaluation=False 只影响 argv(train 入口),env 构造与原流程一致
    _, env = invocation({**profile, "full_evaluation": False}, IDENTITY)
    repeats = str(env.get("HAI_TEST_ROLLOUT_REPEATS", "2"))
    final_path = ROOT / "runs/train" / IDENTITY / "submission/final.json"
    command = [
        sys.executable, "run_test_candidate.py",
        "--run-id", IDENTITY + "-test",
        "--benchmark", profile["benchmark"],
        "--harness", "opencode",
        "--repeats", repeats,
        "--patch-json", str(final_path),
    ]
    directory = ROOT / "runs/local_experiments" / IDENTITY
    execute(command, env, "test_selected", directory)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
