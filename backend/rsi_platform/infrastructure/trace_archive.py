"""Store received business evidence by its content digest in a run directory."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Protocol

from rsi_platform.infrastructure.files import write_bytes
from rsi_platform.protocols.model import InfrastructureError, canonical



class TraceArchive(Protocol):
    def save(self, raw: dict, attachments: dict[str, bytes]) -> str: ...


class LocalTraceArchive:
    def __init__(self, root: Path):
        self.root = root

    def save(self, raw: dict, attachments: dict[str, bytes]) -> str:
        payload = canonical(raw)
        trace_digest = hashlib.sha256(payload).hexdigest()
        for sha, data in attachments.items():
            if hashlib.sha256(data).hexdigest() != sha:
                raise InfrastructureError("Trace attachment differs from its archive digest")
        for sha, data in attachments.items():
            path = self.root / "artifacts" / sha
            if not path.exists():
                write_bytes(path, data)
        path = self.root / "traces" / f"{trace_digest}.json"
        if not path.exists():
            write_bytes(path, payload)
        return trace_digest
