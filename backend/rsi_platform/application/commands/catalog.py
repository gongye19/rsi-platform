"""Describe supported runtimes and fetch pinned optimizer sources."""
from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from rsi_platform.application.setup.platform import load_platform_config
from rsi_platform.infrastructure.optimizer.sandbox import fetch_source
from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOL
from rsi_platform.integrations.harnesses.capabilities import group_catalog
from rsi_platform.integrations.harnesses.runtimes import catalog_revision, specs_for
from rsi_platform.integrations.harnesses.runtimes.audit import source_inventory
from rsi_platform.integrations.harnesses.runtimes.releases import catalog_records
from rsi_platform.integrations.optimizers.compatibility import catalog_targets, group_coverage
from rsi_platform.integrations.optimizers.manifests import OPTIMIZERS, optimizer_versions, resolve_optimizer


def _optimizer_version(optimizer, native, family: str, version: str) -> dict:
    record = {"id": optimizer.id, "commit": optimizer.commit, "registration": optimizer.registration,
              "target_compatibility": catalog_targets(native, optimizer, family=family, version=version)}
    if optimizer.benchmark_adapter is not None:
        record["benchmark_adapter"] = optimizer.benchmark_adapter.identity
    else:
        record["evidence_inputs"] = optimizer.identity["evidence_inputs"]
    if optimizer.upstream_version:
        record["upstream_version"] = optimizer.upstream_version
    return record


def catalog() -> list[dict]:
    releases = catalog_records()
    for release in releases:
        family, version = release["family"], release["version"]
        native = specs_for(family, version)
        optimizers = {}
        if release["maintenance"] == "active":
            for name, default in OPTIMIZERS.items():
                versions = {optimizer.version: _optimizer_version(optimizer, native, family, version)
                            for optimizer in optimizer_versions(name)}
                targets = versions[default.version]["target_compatibility"]
                optimizers[name] = {**default.identity, "registration": default.registration,
                                    "supported_targets": group_coverage(targets),
                                    "target_compatibility": targets}
                if len(versions) > 1:
                    optimizers[name]["versions"] = versions
        release["bundle"] = {
            "protocol": BUNDLE_PROTOCOL, "catalog_revision": catalog_revision(family, version),
            "native_components": [asdict(spec) for spec in native],
            "capability_groups": group_catalog(spec.component for spec in native),
            "author_optimizers": optimizers,
        }
        audit = source_inventory(family, version)
        if audit is not None:
            release["source_inventory"] = audit
    return releases


def fetch_optimizer(algorithm: str, destination: Path | None, *, commit: str | None = None,
                    platform_config: Path | None = None) -> dict:
    name, _, version = algorithm.partition("@")
    optimizer = resolve_optimizer(name, commit, version=version or None)
    if destination is None:
        platform = load_platform_config(platform_config)
        if platform is None:
            raise ValueError("Provide a destination for the source archive or select platform.toml")
        destination = Path(platform.optimizer_artifacts(f"{optimizer.name}@{optimizer.version}")["source_archive"])
    fetch_source(optimizer, destination)
    return {**optimizer.identity, "destination": str(destination.resolve())}
