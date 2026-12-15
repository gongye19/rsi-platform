"""Start a reference DataClaw or FDA service for historical experiment replay."""

import argparse
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAMES = ("dataclaw", "fdabench")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", choices=NAMES, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--parallel", type=int, default=4)
    parser.add_argument("--harnesslens", type=Path, default=HERE.parents[3] / "harnesslens")
    parser.add_argument("--service", choices=("benchmark", "business"), required=True)
    args = parser.parse_args()
    if args.parallel < 1:
        parser.error("--parallel must be positive")
    env_key = "RSI_BENCHMARK_TOKEN" if args.service == "benchmark" else "RSI_BUSINESS_TOKEN"
    token = os.environ.get(env_key)
    if not token:
        parser.error(f"Set {env_key} before starting the service")

    checkout = args.harnesslens.resolve()
    sys.path.append(str(checkout))
    os.environ["HARNESSLENS_ROOT"] = str(checkout)
    from harnesslens.core.config import load_repo_env
    from providers import Dataset
    from service_http import serve

    load_repo_env(checkout)
    output = args.output.resolve()
    os.environ["HAI_FDABENCH_ARTIFACTS"] = str(output)
    dataset = Dataset(args.benchmark)
    if args.service == "benchmark":
        from providers import BenchmarkService

        serve(BenchmarkService(dataset, {"evaluation": token}, output, args.parallel))
    else:
        from business_service import BusinessService

        serve(BusinessService(dataset, token, output, args.parallel))


if __name__ == "__main__":
    main()
