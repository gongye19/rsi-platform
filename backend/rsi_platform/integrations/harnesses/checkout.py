"""Translate native and checkout paths and seed a checkout without invoking Git."""
from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

from rsi_platform.integrations.harnesses.git_manifest import (
    COMPACT_FORMAT,
    FULL_FORMAT,
    segment,
    validate_compact_manifest,
    validate_manifest,
)
from rsi_platform.integrations.harnesses.native_files import (
    MAX_FILE_BYTES,
    check_distinct_paths,
    checked_files,
    decode_native_file,
)
from rsi_platform.integrations.harnesses.runtimes import specs_for
from rsi_platform.protocols.model import canonical

MANIFEST_PATH = "harness.json"


def _bundle_roots(runtime: dict) -> set[str]:
    """Top-level bundle directories the runtime reads besides the project itself, such as `skills`."""
    if not isinstance(runtime, dict) or not all(isinstance(runtime.get(key), str) for key in ("family", "version")):
        raise ValueError("Git harness runtime requires a family and an exact version")
    roots = {spec.location.split("/", 1)[0] for spec in specs_for(runtime["family"], runtime["version"])}
    return roots - {"project"}


def checkout_paths_for(bundle_paths: Iterable[str], runtime: dict) -> dict[str, str]:
    """Map bundle paths to a checkout whose root is the native project directory.

    `project/AGENTS.md` is stored as `AGENTS.md`; a runtime root such as `skills/x/SKILL.md` keeps its path.
    Paths that `bundle_paths_for` could not map back to themselves are refused.
    """
    roots = _bundle_roots(runtime)
    mapping = {}
    for path in bundle_paths:
        top, _, rest = path.partition("/")
        if top == "project" and rest.split("/", 1)[0] in roots:
            raise ValueError(f"{path} would be stored as {rest}, which the runtime reads as its own {rest.split('/', 1)[0]}/ directory")
        if top != "project" and top not in roots:
            raise ValueError(f"Harness file must be under project/ or one of {', '.join(sorted(roots))}/: {path}")
        mapping[path] = rest if top == "project" else path
    check_distinct_paths([MANIFEST_PATH, *mapping.values()])
    return mapping


def bundle_paths_for(checkout_paths: Iterable[str], runtime: dict) -> dict[str, str]:
    """The inverse of `checkout_paths_for`: bundle path for each file found in a checkout."""
    roots = _bundle_roots(runtime)
    return {path if path.split("/", 1)[0] in roots else f"project/{path}": path for path in sorted(checkout_paths)}


def _seed_file_paths(native: Path) -> dict[str, str]:
    if not native.is_dir():
        raise ValueError("Git seed requires a directory of native Harness files")
    paths = []
    for root, directories, names in os.walk(native):
        directory = Path(root)
        if directory == native and ".git" in directories:
            directories.remove(".git")
        for name in directories:
            if (directory / name).is_symlink():
                raise ValueError(f"Seed input must be a regular directory: {directory / name}")
        paths.extend((directory / name).relative_to(native).as_posix() for name in names)
    paths = sorted(set(paths) - {MANIFEST_PATH, ".git"})
    check_distinct_paths([MANIFEST_PATH, *paths])
    return {path: path for path in paths}


def _seed_files(native: Path, indexed_paths: dict[str, str]) -> dict[str, str]:
    files = {}
    for name, git_path in indexed_paths.items():
        target = native / git_path
        if any(path.is_symlink() for path in (target, *target.parents) if path.is_relative_to(native)) or not target.is_file():
            raise ValueError(f"Seed input must be a regular file: {name}")
        if (size := target.stat().st_size) > MAX_FILE_BYTES:
            raise ValueError(f"Native file is {size} bytes, above the {MAX_FILE_BYTES}-byte limit: {name}")
        files[name] = decode_native_file(name, target.read_bytes())
    return checked_files(files)


def seed_harness(spec: dict, native: Path, checkout: Path) -> dict:
    # Reusing a published checkout as a seed must not copy its acceptance claim.
    if isinstance(spec, dict) and spec.get("format") == COMPACT_FORMAT:
        spec = {key: value for key, value in spec.items() if key != "experiment"}
    identity = {"harness_id", "runtime"}
    if not isinstance(spec, dict) or spec.keys() - {"business_id"} not in (identity, identity | {"format"}, identity | {"files", "resources"}):
        raise ValueError("Seed spec requires harness_id and runtime")
    business_id = segment(spec["business_id"], "business ID") if "business_id" in spec else None
    harness_id = segment(spec["harness_id"], "harness ID")
    native = native.resolve()
    if "files" in spec:
        if business_id is None:
            raise ValueError("An indexed seed requires business_id")
        if not isinstance(spec["files"], list):
            raise ValueError("Seed spec requires an explicit files array")
        indexed_paths = checkout_paths_for(spec["files"], spec["runtime"])
        files = _seed_files(native, indexed_paths)
        manifest = {**spec, "format": FULL_FORMAT, "origin": {"stage": "baseline"}}
        validate_manifest(manifest, files, business_id, harness_id)
    else:
        manifest = {"format": COMPACT_FORMAT, **spec}
        manifest.pop("business_id", None)
        validate_compact_manifest(manifest, business_id, harness_id)
        indexed_paths = _seed_file_paths(native)
        files = _seed_files(native, indexed_paths)
    checkout = checkout.resolve()
    content = {checkout / git_path: files[name].encode() for name, git_path in indexed_paths.items()}
    content[checkout / MANIFEST_PATH] = canonical(manifest) + b"\n"
    for path in content:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"Git seed destination must be a regular file: {path}")
        for parent in path.parents:
            if parent.is_relative_to(checkout) and (parent.is_symlink() or (parent.exists() and not parent.is_dir())):
                raise ValueError(f"Git seed destination must be a regular directory: {parent}")
    for path, body in content.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    return {"state": "git_baseline_files_written", "path": str(checkout), "files": sorted(indexed_paths.values())}


def read_checkout(folder: Path, runtime: dict) -> dict[str, str]:
    return _seed_files(folder, bundle_paths_for(_seed_file_paths(folder), runtime))
