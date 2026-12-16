"""Atomic UTF-8 and byte output for local artifacts."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


def write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def json_bytes(item: dict) -> bytes:
    return json.dumps(item, ensure_ascii=False, indent=2, allow_nan=False).encode() + b"\n"


def write_json(path: Path, item: dict) -> None:
    write_bytes(path, json_bytes(item))
