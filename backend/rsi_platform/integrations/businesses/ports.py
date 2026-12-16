"""Interfaces for running a complete business task, and the registered connectors that implement them."""
from __future__ import annotations

from typing import Protocol

from rsi_platform.integrations.businesses.http_runner import HttpBusinessEndpoint
from rsi_platform.integrations.harnesses.bundle import NativeBundle
from rsi_platform.integrations.harnesses.git_manifest import GitDelivery
from rsi_platform.protocols.model import BusinessResult, Candidate


class BusinessRunner(Protocol):
    """Execute a complete business task against an uploaded native candidate."""

    def run_bundle(self, candidate: Candidate, task: dict, request_id: str,
                   delivery: GitDelivery, upload: dict) -> BusinessResult: ...


class BusinessEndpoint(Protocol):
    def capabilities(self, timeout: float) -> dict: ...
    def runner(self, native_bundle: NativeBundle, timeout: float, poll: float) -> BusinessRunner: ...


_ENDPOINTS = {"http": HttpBusinessEndpoint, "http@v1": HttpBusinessEndpoint}


def business_endpoint(config: dict) -> BusinessEndpoint:
    adapter = config.get("adapter", "http")
    if not isinstance(adapter, str) or adapter not in _ENDPOINTS:
        raise ValueError(f"Unknown business adapter. Available: {', '.join(_ENDPOINTS)}")
    return _ENDPOINTS[adapter](config)
