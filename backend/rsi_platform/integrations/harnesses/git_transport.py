"""Git subprocess boundary and annotated acceptance records for immutable release tags."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from rsi_platform.protocols.model import InfrastructureError, canonical

PLATFORM_ID = ("-c", "user.name=RSI Platform", "-c", "user.email=rsi-platform@localhost")
VERSION = re.compile(r"refs/tags/v(0|[1-9][0-9]{0,17})")
RELEASE_RECORD = b"RSI-Release-Manifest: "
MANIFEST_LIMIT = 1_048_576


def _git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR"):
        env.pop(key, None)
    try:
        output = subprocess.run(["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", "-c", "protocol.ext.allow=never",
                                 *args], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
                                timeout=60, env=env)
    except subprocess.TimeoutExpired as exc:
        raise InfrastructureError(f"Git {args[0]} timed out after {exc.timeout:.0f}s for the configured harness repository") from exc
    except subprocess.CalledProcessError as exc:
        lines = (exc.stderr or b"").decode(errors="replace").strip().splitlines()
        detail = f": {lines[-1][:300]}" if lines else ""
        raise InfrastructureError(f"Git {args[0]} failed for the configured harness repository{detail}") from exc
    return output.stdout


def checkout_status(directory: Path, loaded_commit: str) -> dict:
    """Report the loaded SHA, including drift since the service last loaded its working tree."""
    if not (directory / ".git").exists():
        raise ValueError("Expected the root of the Harness checkout")
    head = _git(directory, "rev-parse", "--verify", "HEAD").decode().strip()
    dirty = head != loaded_commit or bool(_git(directory, "status", "--porcelain", "--untracked-files=normal"))
    return {"git_commit": loaded_commit, "dirty": dirty}


def next_version(root: Path, remote: str) -> str:
    tags = _git(root, "ls-remote", "--tags", "--refs", "--", remote, "v*")
    numbers = [int(match[1]) for row in tags.decode().splitlines()
               if (match := VERSION.fullmatch(row.split("\t")[1]))]
    return f"v{max(numbers, default=0) + 1}"


def release_tag(root: Path, commit: str, manifest: dict) -> str:
    """Keep the offline receipt out of the checkout and human commit history."""
    origin = manifest["origin"].copy()
    version = origin.pop("version")
    origin.pop("run_id")
    record = canonical({**manifest, "origin": origin})
    if len(record) > MANIFEST_LIMIT:
        raise ValueError("Git Harness release record exceeds its size limit")
    body = b"RSI Benchmark accepted\n\n" + RELEASE_RECORD + record + b"\n"
    _git(root, *PLATFORM_ID, "-c", "tag.gpgSign=false", "tag", "-a", "--cleanup=verbatim",
         "-F", "-", version, commit, data=body)
    return _git(root, "rev-parse", f"refs/tags/{version}").decode().strip()


def annotated_release(root: Path, remote: str, commit: str, message: bytes) -> dict | None:
    """Resolve a receipt even for pinned SHA reads. Only fetch tags peeled to this commit."""
    runs = [line.removeprefix(b"RSI-Run: ") for line in message.splitlines() if line.startswith(b"RSI-Run: ")]
    if len(runs) != 1:
        return None
    tags = _git(root, "ls-remote", "--tags", "--", remote, "v*")
    for row in tags.decode().splitlines():
        target, _, name = row.partition("\t")
        ref = name.removesuffix("^{}")
        if target != commit or name == ref or not VERSION.fullmatch(ref):
            continue
        # Store this tag in the isolated repository so an archived baseline works offline.
        _git(root, "fetch", "--quiet", "--no-tags", "--", remote, f"{ref}:{ref}")
        if int(_git(root, "cat-file", "-s", ref)) > MANIFEST_LIMIT + 1024:
            raise ValueError("Oversized release tag")
        raw = _git(root, "cat-file", "tag", ref)
        version = ref.removeprefix("refs/tags/")
        if not raw.startswith(f"object {commit}\ntype commit\ntag {version}\n".encode()):
            continue
        records = [line[len(RELEASE_RECORD):] for line in raw.splitlines() if line.startswith(RELEASE_RECORD)]
        if not records:
            continue
        if len(records) != 1:
            raise ValueError("Ambiguous Git Harness release record")
        record = json.loads(records[0])
        if not isinstance(record, dict) or not isinstance(record.get("origin"), dict):
            raise ValueError("Invalid Git Harness release record")
        record["origin"].update(version=version, run_id=runs[0].decode())
        return record
    return None
