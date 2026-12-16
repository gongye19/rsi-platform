"""Native resource coordinates whose serialization defines published catalog IDs."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class NativeSpec:
    component: str
    location: str
    kind: str
    selectors: tuple[tuple[str, ...], ...] = ()
    evidence: str = "native_loaded"
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class NativeTextEdit:
    role: str
    selectors: tuple[tuple[str, ...], ...]
    create: bool = False
