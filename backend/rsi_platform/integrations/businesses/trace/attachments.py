"""Fetch and verify artifacts declared by the business Trace."""
from __future__ import annotations

import base64
import binascii
import hashlib

from rsi_platform.infrastructure.http import JsonHttp
from rsi_platform.protocols.model import InfrastructureError


def collect_attachments(http: JsonHttp, trace: dict, *, deadline: float) -> dict[str, bytes]:
    blobs = {}
    for item in trace["attachments"]:
        size, sha = item["size_bytes"], item["sha256"]
        if "content_b64" in item:
            try:
                data = base64.b64decode(item["content_b64"], validate=True)
            except (ValueError, binascii.Error) as exc:
                raise InfrastructureError("Invalid inline trace attachment encoding") from exc
        else:
            data = http.read(item["uri"], body=None, deadline=deadline, limit=size, accept="application/octet-stream")
        if len(data) != size or hashlib.sha256(data).hexdigest() != sha:
            raise InfrastructureError("Trace attachment differs from its declared size or digest")
        blobs[sha] = data
    return blobs
