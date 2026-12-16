"""Shared configuration and wire value validation."""
from __future__ import annotations

import math
import re

from rsi_platform.protocols.model import ActivationRejected

HEX = re.compile(r"[a-f0-9]{64}")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")


def required_text(section: dict, key: str) -> str:
    value = section.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a nonempty string")
    return value


def positive(value, name: str, *, integer: bool = False):
    if (type(value) not in ((int,) if integer else (int, float)) or not math.isfinite(value) or value <= 0):
        raise ValueError(f"{name} must be positive" + (" integer" if integer else ""))
    return value


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ActivationRejected(message)


def check_fields(actual: dict, expected: dict, *, what: str = "Runtime receipt") -> None:
    for key, value in expected.items():
        require(actual.get(key) == value, f"{what} mismatch: {key}")
