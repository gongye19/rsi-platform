"""Locate and read the operator's shared platform configuration."""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from rsi_platform.protocols.validation import IDENTIFIER, required_text

PLATFORM_SCHEMA = "rsi.platform-config.v1"
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
BUDGET_FIELDS = {"max_trials", "max_proposals", "max_parallel_trials"}
VALIDATION_FIELDS = {"repeats", "min_correct_delta", "trial_score_delta"}
CAPTURE_FIELDS = {"optimizer_debug", "optimizer_exports"}


def table(document: dict, key: str, allowed: set[str]) -> dict:
    data = document.get(key, {})
    if not isinstance(data, dict):
        raise ValueError(f"{key} must be a table")
    if unknown := data.keys() - allowed:
        raise ValueError(f"Unknown fields in {key}: {', '.join(sorted(unknown))}")
    return data


def reference(value: str) -> tuple[str, str]:
    if not isinstance(value, str):
        raise ValueError("Expected an id@version string")
    name, separator, version = value.partition("@")
    if not separator or not _NAME.fullmatch(name) or not IDENTIFIER.fullmatch(version):
        raise ValueError(f"Expected an id@version reference: {value}")
    return name, version


@dataclass(frozen=True)
class PlatformConfig:
    path: Path
    state_dir: Path
    defaults: dict
    entries: dict

    @property
    def benchmark_registry(self) -> Path:
        return self.state_dir / "benchmarks.sqlite3"

    def entry(self, kind: str, identity: str, allowed: set[str], *, optional: bool = False) -> dict:
        reference(identity)
        entries = self.entries.get(kind, {})
        if identity not in entries and not optional:
            raise ValueError(f"{self.path}: missing registration {kind}.{identity}")
        return table(entries, identity, allowed)

    def optimizer_artifacts(self, identity: str) -> dict:
        artifact = self.entry("optimizer_artifacts", identity, {"source_archive", "sandbox_image"}, optional=True)
        name, version = reference(identity)
        source = self.state_dir / "optimizer-sources" / name / f"{version}.tar.gz"
        if "source_archive" in artifact:
            source = self.path.parent / Path(required_text(artifact, "source_archive")).expanduser()
        return {**artifact, "source_archive": str(source.resolve())}


def load_platform_config(path: Path | None = None, *, recorded: Path | None = None) -> PlatformConfig | None:
    configured = os.environ.get("RSI_CONFIG")
    default = Path("configs/platform.toml")
    if path is None:
        if configured == "":
            raise ValueError("RSI_CONFIG is empty. Supply a platform TOML path or unset it")
        path = Path(configured) if configured else recorded
    if path is None:
        if not default.exists() and not default.is_symlink():
            return None
        path = default
    path = path.expanduser().resolve()
    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    groups = {"businesses", "benchmarks", "harness_repositories", "workers", "optimizer_artifacts", "evidence"}
    if document.get("schema") != PLATFORM_SCHEMA:
        raise ValueError(f'{path}: a platform configuration requires schema = "{PLATFORM_SCHEMA}"')
    if unknown := document.keys() - {"schema", "storage", "defaults", *groups}:
        raise ValueError(f"{path}: unknown platform tables: {', '.join(sorted(unknown))}")
    entries = {}
    for kind in sorted(groups):
        entries[kind] = document.get(kind, {})
        if not isinstance(entries[kind], dict):
            raise ValueError(f"Invalid {kind} table in {path}")
        for ref, entry in entries[kind].items():
            reference(ref)
            if not isinstance(entry, dict):
                raise ValueError(f"Invalid registration {kind}.{ref} in {path}")
    defaults = table(document, "defaults", {"worker", "budget", "validation", "capture"})
    for name, fields in (("budget", BUDGET_FIELDS), ("validation", VALIDATION_FIELDS), ("capture", CAPTURE_FIELDS)):
        table(defaults, name, fields)
    if "worker" in defaults:
        reference(required_text(defaults, "worker"))
    storage = table(document, "storage", {"state_dir"})
    state_dir = Path(required_text(storage, "state_dir")).expanduser() if "state_dir" in storage else Path(".rsi")
    return PlatformConfig(path, (path.parent / state_dir).resolve(), defaults, entries)
