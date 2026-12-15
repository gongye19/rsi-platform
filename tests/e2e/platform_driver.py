"""Platform-side CLI and Git helpers for isolated business trials."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from rsi_platform.infrastructure.files import write_json

PROJECT = Path(__file__).resolve().parents[2]


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.STDOUT, text=True, timeout=25).strip()

def commit(root: Path, title: str) -> str:
    git(root, "add", "--all")
    git(root, "-c", "user.name=RSI synthetic fixture", "-c", "user.email=rsi@example.invalid",
        "-c", "commit.gpgSign=false", "commit", "-m", title)
    return git(root, "rev-parse", "HEAD")

def cli(env: dict, *args, expect=0, timeout=420) -> dict:
    proc = subprocess.run([sys.executable, "-m", "rsi_platform.cli", *map(str, args)],
                          cwd=PROJECT, env=env, text=True, capture_output=True, timeout=timeout)
    if proc.returncode != expect:
        raise RuntimeError(proc.stderr + proc.stdout)
    return json.loads(proc.stdout) if expect == 0 else {"error": proc.stderr.strip()}

def seed_git_demo(root, editor, env, repository, runtime, files, index):
    baseline_ref = repository.release_ref("v0")
    source = root / "baseline-source"
    for name, value in files.items():
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(value, encoding="utf-8")
    seed_spec = root / "git-seed.json"
    write_json(seed_spec, {"business_id": repository.business_id, "harness_id": repository.harness_id,
                           "runtime": runtime, "files": sorted(files), "resources": index})
    cli(env, "git-seed", seed_spec, source, editor)
    baseline_commit = commit(editor, "Initial version of the business harness")
    git(editor, "push", "--atomic", "--", repository.repository, "main", f"{baseline_commit}:{baseline_ref}")
    return baseline_ref, baseline_commit
