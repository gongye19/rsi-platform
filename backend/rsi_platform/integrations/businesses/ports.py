"""Interfaces for running a complete business task."""
from __future__ import annotations

from typing import Protocol, runtime_checkable

from rsi_platform.integrations.harnesses.bundle import NativeBundle
from rsi_platform.protocols.model import BusinessResult, Candidate
from rsi_platform.integrations.harnesses.git_manifest import GitDelivery


class BusinessRunner(Protocol):
    def run(self, candidate: Candidate, task: dict, request_id: str, split: str) -> BusinessResult: ...


@runtime_checkable
class BundleRunner(Protocol):
    def run_bundle(self, candidate: Candidate, task: dict, request_id: str,
                   delivery: GitDelivery, upload: dict) -> BusinessResult: ...


@runtime_checkable
class GitRefRunner(Protocol):
    def run_git(self, candidate: Candidate, task: dict, request_id: str, delivery: GitDelivery) -> BusinessResult: ...


class NativeBusinessRunner(BusinessRunner, BundleRunner, Protocol):
    """Execute a complete business task against an uploaded native candidate."""


class BusinessEndpoint(Protocol):
    def capabilities(self, timeout: float) -> dict: ...
    def runner(self, adapter: NativeBundle, timeout: float, poll: float, *,
               unified_trace: bool) -> NativeBusinessRunner: ...
