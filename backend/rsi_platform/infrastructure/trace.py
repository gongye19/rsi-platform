"""Store received business evidence by its content digest in a run directory."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from rsi_platform.infrastructure.files import write_bytes
from rsi_platform.protocols.model import InfrastructureError, canonical

SHA256 = re.compile(r"[0-9a-f]{64}")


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

    def read(self, trace_digest: str) -> dict:
        if not SHA256.fullmatch(trace_digest):
            raise ValueError("Invalid archived trace digest")
        return json.loads((self.root / "traces" / f"{trace_digest}.json").read_bytes())
