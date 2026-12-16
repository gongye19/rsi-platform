"""Exact runtime releases whose native resources the platform can load."""
from __future__ import annotations

import re
import tomllib
from dataclasses import asdict, dataclass
from importlib.resources import files

from rsi_platform.protocols.validation import HEX

BUNDLE_OPERATION = "edit_native_resources"


def _load_releases() -> dict:
    root = files(__package__).joinpath("runtimes")
    releases = {}
    for family in sorted(root.iterdir(), key=lambda path: path.name):
        versions = family.joinpath("releases")
        if not versions.is_dir():
            continue
        family_id = family.name.replace("_", "-")
        for path in sorted(versions.iterdir(), key=lambda path: path.name):
            if not path.name.endswith(".toml"):
                continue
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            version = path.name.removesuffix(".toml")
            if (data.get("schema") != "rsi.runtime-release.v1" or data.get("family") != family_id
                    or data.get("exact_version") != version or data.get("maintenance") not in {"active", "replay"}
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", data.get("mapping", ""))
                    or not HEX.fullmatch(data.get("catalog_revision", ""))
                    or not re.fullmatch(r"[0-9a-f]{40}", data.get("source", {}).get("commit", ""))):
                raise ValueError(f"Invalid runtime release manifest: {family.name}/{path.name}")
            releases[family_id, version] = data
    return releases


_TARGETS = _load_releases()
ACTIVE_RELEASES = frozenset(key for key, row in _TARGETS.items() if row["maintenance"] == "active")


def opencode_uses_v1_config(version: str) -> bool:
    resolve("opencode", version)
    return _TARGETS["opencode", version]["config_generation"] == "v1"


@dataclass(frozen=True)
class Component:
    id: str
    operation: str
    protocol: str
    loader: str
    evidence: str


@dataclass(frozen=True)
class RuntimeRelease:
    family: str
    version: str
    profile: str
    source_commit: str

    def runtime_lock(self, artifact_digest: str, *, catalog_revision: str) -> dict:
        if not isinstance(artifact_digest, str) or not HEX.fullmatch(artifact_digest):
            raise ValueError("Runtime artifact_digest must be lowercase SHA-256")
        return {"family": self.family, "version": self.version, "profile": self.profile,
                "source_commit": self.source_commit, "catalog_revision": catalog_revision,
                "artifact_digest": artifact_digest}


_RELEASES = {key: RuntimeRelease(row["family"], row["exact_version"], row["reference_launch"], row["source"]["commit"])
             for key, row in _TARGETS.items()}


def resolve(family: str, version: str) -> RuntimeRelease:
    try:
        return _RELEASES[family, version]
    except KeyError:
        raise ValueError(f"RUNTIME_VERSION_UNSUPPORTED: {family} {version}") from None


def runtime_mapping(family: str, version: str) -> tuple[str, str]:
    resolve(family, version)
    release = _TARGETS[family, version]
    return release["mapping"], release["catalog_revision"]


def catalog_records() -> list[dict]:
    return [{**asdict(release), "maintenance": _TARGETS[key]["maintenance"],
             "native_mapping": _TARGETS[key]["mapping"],
             "component_catalog_status": _TARGETS[key]["component_catalog_status"]}
            for key, release in _RELEASES.items()]
