"""Publish a reviewed harness directory. No experiment database or local Git history required."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "backend"))
from rsi_platform.application.commands.publish import publish_directory
from rsi_platform.protocols.model import ActivationRejected, InfrastructureError


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--harness", required=True, type=Path, help="审核通过的 harness/ 目录")
    parser.add_argument("--repo", required=True, help="目标 Harness Git 仓库路径或 URL")
    parser.add_argument("--branch", default="work")
    parser.add_argument("--version", help="默认使用下一个标签，例如 v2")
    parser.add_argument("--message")
    args = parser.parse_args()
    try:
        result = publish_directory(args.harness, args.repo, args.version, branch=args.branch, message=args.message)
    except (ValueError, TypeError, KeyError, OSError, ActivationRejected, InfrastructureError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
