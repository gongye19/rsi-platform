#!/usr/bin/env python3
"""Download and verify the frozen 116-task DataClawBench bundle."""

import argparse
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="Cached pinned upstream archive")
    parser.add_argument("--data-root", type=Path, help="Destination for the offline bundle")
    args = parser.parse_args()

    from harnesslens.benchmarks.dataclaw.adapter import DataClawAdapter
    from harnesslens.benchmarks.dataclaw.prepare import prepare

    adapter = DataClawAdapter(ROOT)
    destination = prepare(ROOT, args.data_root or adapter.data_root, args.archive)
    split = adapter.split()
    print(f"DataClawBench assets verified at {destination} ({len(split.train)} TRAIN, {len(split.test)} TEST)")


if __name__ == "__main__":
    main()
