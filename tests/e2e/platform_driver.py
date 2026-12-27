"""Platform-side CLI and Git helpers for isolated business trials."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from rsi_platform.infrastructure.files import write_json
from rsi_platform.integrations.harnesses.checkout import checkout_paths_for

PROJECT = Path(__file__).resolve().parents[2]


def git(root: Path, *args: str, env: dict | None = None) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.STDOUT,
                                   text=True, timeout=25, env=env).strip()

def commit(root: Path, title: str, *, timestamp: str | None = None) -> str:
    git(root, "add", "--all")
    env = None if timestamp is None else {**os.environ, "GIT_AUTHOR_DATE": timestamp, "GIT_COMMITTER_DATE": timestamp}
    git(root, "-c", "user.name=RSI synthetic fixture", "-c", "user.email=rsi@example.invalid",
        "-c", "commit.gpgSign=false", "commit", "-m", title, env=env)
    return git(root, "rev-parse", "HEAD")

def cli(env: dict, *args, expect=0, timeout=420) -> dict:
    proc = subprocess.run([sys.executable, "-m", "rsi_platform.cli", *map(str, args)],
                          cwd=PROJECT, env=env, text=True, capture_output=True, timeout=timeout)
    if proc.returncode != expect:
        raise RuntimeError(proc.stderr + proc.stdout)
    return json.loads(proc.stdout) if expect == 0 else {"error": proc.stderr.strip()}

def publish(env, folder, repo, version=None, *, expect=0):
    args = [sys.executable, PROJECT / "publish.py", "--harness", folder, "--repo", repo]
    if version:
        args.extend(["--version", version])
    proc = subprocess.run(args, cwd=PROJECT, env=env, text=True, capture_output=True, timeout=60)
    if proc.returncode != expect:
        raise RuntimeError(proc.stderr + proc.stdout)
    return json.loads(proc.stdout) if expect == 0 else proc.stderr


def seed_git_demo(root, editor, env, repository, runtime, files, index=None):
    baseline_ref = repository.release_ref("v0")
    source = root / "baseline-source"
    for name, git_path in checkout_paths_for(files, runtime).items():
        target = source / git_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(files[name], encoding="utf-8")
    seed_spec = root / "git-seed.json"
    spec = {"business_id": repository.business_id, "harness_id": repository.harness_id,
            "runtime": {"family": runtime["family"], "version": runtime["version"]}}
    if index is not None:
        spec.update(runtime=runtime, files=sorted(files), resources=index)
    write_json(seed_spec, spec)
    cli(env, "git-seed", seed_spec, source, editor)
    baseline_commit = commit(editor, "Initial version of the business harness")
    git(editor, "push", "--atomic", "--", repository.repository, f"HEAD:{repository.release_branch}", f"{baseline_commit}:{baseline_ref}")
    return baseline_ref, baseline_commit


def push_business_revision(editor: Path, repository) -> str:
    """Simulate a business edit that reintroduces the fixture defect after the first release."""
    branch = repository.release_branch
    git(editor, "fetch", "--no-tags", "--", repository.repository, branch)
    git(editor, "switch", "--detach", "FETCH_HEAD")
    git(editor, "restore", "--source=main", "--", ".")
    revision = commit(editor, "Reproduce the original invoice calculation for another trial")
    git(editor, "push", "--", repository.repository, f"HEAD:{branch}")
    return revision
