"""Canonical digests, candidate identity, business results, and the platform's error types."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


class ExperimentError(RuntimeError):
    code = "experiment_error"


class ActivationRejected(ExperimentError):
    code = "activation_rejected"


class InfrastructureError(ExperimentError):
    code = "infrastructure_error"


@dataclass(frozen=True)
class Binding:
    agent_id: str
    business_revision: str
    runtime_id: str
    family: str
    runtime_version: str
    protocol: str
    catalog_revision: str
    slot: str


@dataclass(frozen=True)
class Candidate:
    binding: Binding
    base_digest: str
    native: dict

    @property
    def native_digest(self) -> str:
        return digest(self.native)

    @property
    def id(self) -> str:
        return digest({"binding": asdict(self.binding), "base_digest": self.base_digest, "native_digest": self.native_digest})

    def record(self) -> dict:
        return {"candidate_id": self.id, "binding": asdict(self.binding), "base_digest": self.base_digest,
                "native_digest": self.native_digest, "native": self.native}


@dataclass(frozen=True)
class BusinessResult:
    output: str
    evidence: dict
    usage: dict
    raw_trace: dict
    attachments: dict[str, bytes] = field(default_factory=dict)


class BusinessRunFailed(InfrastructureError):
    code = "business_run_failed"

    def __init__(self, result: dict, attachments: dict[str, bytes]):
        super().__init__(f"Remote business run {result['state']} ({result['error']['code']})")
        self.result, self.attachments = result, attachments
