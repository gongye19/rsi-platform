"""Answer a sandboxed optimizer's requests: reflection calls, candidate checks, trials within budget, and its selection."""
from __future__ import annotations

import asyncio
import base64
import binascii
from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Generic, TypeVar

from rsi_platform.integrations.harnesses.bundle import BUNDLE_OPERATION, NativeBundle
from rsi_platform.integrations.inputs import InputSnapshot
from rsi_platform.integrations.optimizers.manifests import CONTENT_ADDRESSED_IMAGE, OptimizerManifest
from rsi_platform.integrations.optimizers.native_projection import NativeProjection
from rsi_platform.integrations.optimizers.text_projection import TextProjection
from rsi_platform.protocols.budget import TrialBudget
from rsi_platform.protocols.diagnostics import step
from rsi_platform.protocols.model import InfrastructureError, canonical, digest
from rsi_platform.protocols.validation import positive, required_text


def optimizer_projection(bundle: NativeBundle, optimizer: OptimizerManifest) -> NativeProjection | TextProjection:
    """Present the edit plan the way the optimizer works: a native worktree or named text components."""
    if optimizer.operation == BUNDLE_OPERATION:
        return NativeProjection(bundle, optimizer)
    return TextProjection(bundle, optimizer)


@dataclass(frozen=True, kw_only=True)
class SearchConfig:
    optimizer: OptimizerManifest
    native_bundle: NativeBundle
    parameters: dict
    reflection_model: dict
    max_trials: int
    max_proposals: int
    benchmark_method: str | None
    trace_events: tuple[str, ...]
    validation_repeats: int = 1
    capture: dict | None = None
    inputs: tuple[InputSnapshot, ...] = ()


@dataclass(frozen=True, kw_only=True)
class EvidenceConfig:
    optimizer: OptimizerManifest
    native_bundle: NativeBundle
    parameters: dict
    reflection_model: dict
    max_proposals: int
    capture: dict
    inputs: tuple[InputSnapshot, ...]


Config = TypeVar("Config", SearchConfig, EvidenceConfig)


class OptimizerHost(Generic[Config]):
    def __init__(self, config: Config, reflection, launch):
        self.config = config
        self.optimizer = config.optimizer
        self.projection = optimizer_projection(config.native_bundle, self.optimizer)
        self.reflection = reflection
        self.launch = launch
        capture = config.capture or {}
        self.debug = capture.get("optimizer_debug", False)
        declared_exports = {item["id"]: item for item in self.optimizer.exports}
        requested_exports = capture.get("optimizer_exports", [])
        if unknown := set(requested_exports) - declared_exports.keys():
            raise ValueError(f"Unknown optimizer exports for {self.optimizer.name}: {', '.join(sorted(unknown))}")
        self.exports = {name: declared_exports[name] for name in requested_exports}
        self.options = config.parameters.copy()
        self.source = Path(required_text(self.options, "source_archive"))
        with step("校验算法源码", "源码包与内置 SHA-256 必须一致。请核对 source_archive 或重新下载指定版本。"):
            self.optimizer.verify_source(self.source)
        del self.options["source_archive"]
        self.timeout = positive(self.options.pop("timeout_seconds", 1800), "optimizer.timeout_seconds")
        if self.optimizer.image is None:
            image = self.options.pop("sandbox_image", "")
            if not isinstance(image, str) or not CONTENT_ADDRESSED_IMAGE.fullmatch(image):
                raise ValueError("A content-addressed parameters.sandbox_image is required")
            self.optimizer = replace(self.optimizer, image=image)

    @staticmethod
    def _archive(output: Path, relative: str, value, *, append: bool = False) -> None:
        path = output / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("ab" if append else "xb") as stream:
            stream.write(canonical(value) + b"\n")

    async def _reflect(self, output: Path, operation: str, message: dict):
        payload = message["prompt"] if operation == "reflect" else message["request"]
        call = self.reflection.complete if operation == "reflect" else self.reflection.chat
        try:
            with step("调用反思模型", "检查模型网关、凭据、模型名和额度。"):
                response = await asyncio.to_thread(call, payload)
        except Exception as exc:
            if self.debug:
                self._archive(output, "reflections.jsonl", {"call": self.reflection.calls, "operation": operation,
                                               "input": payload, "error": type(exc).__name__}, append=True)
            raise
        if self.debug:
            self._archive(output, "reflections.jsonl", {"call": self.reflection.calls, "operation": operation,
                                           "input": payload, "response": response}, append=True)
        return response

    def _retain(self, output: Path, exported: set[str], message: dict) -> bool:
        name = message["id"]
        if name not in self.exports or name in exported:
            raise ValueError("Unknown or duplicate optimizer artifact")
        try:
            payload = base64.b64decode(message["content_b64"], validate=True)
        except (TypeError, binascii.Error) as exc:
            raise ValueError("Invalid optimizer artifact") from exc
        if not 0 < len(payload) <= 1_048_576:
            raise ValueError("Optimizer artifact exceeds its size limit or is empty")
        path = output / "native" / self.exports[name]["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(payload)
        exported.add(name)
        return True

    def startup(self, plan: dict) -> dict:
        start = {**plan, "artifact_exports": list(self.exports)}
        if self.config.inputs:
            start["evidence"] = [{**item.identity, "count": len(item)} for item in self.config.inputs]
        return start

    async def execute(self, output: Path, start: dict, evaluate_request=None) -> dict:
        snapshots = {snapshot.ref: snapshot for snapshot in self.config.inputs}
        exported = set()

        async def handle(message: dict):
            operation = message.get("operation")
            if operation in {"reflect", "chat"}:
                return await self._reflect(output, operation, message)
            if operation == "artifact":
                return self._retain(output, exported, message)
            if operation == "check_candidate":
                try:
                    self.projection.materialize(message["candidate"])
                except ValueError as error:
                    return str(error)
                return None
            if operation == "evidence_item":
                ref = message.get("ref")
                snapshot = snapshots.get(ref) if isinstance(ref, str) else None
                index = message.get("index")
                if snapshot is None or type(index) is not int or not 0 <= index < len(snapshot):
                    raise ValueError("Optimizer requested an input outside the frozen experiment")
                return snapshot.item(index)
            if operation == "evaluate" and evaluate_request is not None:
                return await evaluate_request(message)
            raise ValueError(f"Unsupported optimizer operation: {operation}")
        log = output / "author.stderr.log"
        log.parent.mkdir()
        with step("运行算法沙箱", "核对算法配置和 Docker 状态，查看本次实验的 author.stderr.log。"):
            selection = await self.launch(self.optimizer, self.source, start, handle, timeout=self.timeout, log=log)
        missing = self.exports.keys() - exported
        if missing:
            self._archive(output, "export-status.json", {"missing": sorted(missing)})
            if any(self.exports[name]["required"] for name in missing):
                raise InfrastructureError("Optimizer did not produce a required artifact")
        return selection


class SearchHost(OptimizerHost[SearchConfig], ABC):
    @abstractmethod
    def plan(self, search_cases, acceptance_count: int) -> dict:
        """Validate the inputs and build the guest startup message."""

    def trial_budget(self, plan: dict, acceptance_count: int) -> TrialBudget:
        search = self.search_trial_budget(acceptance_count)
        return TrialBudget(search=search, retries=0, acceptance=self.config.max_trials - search)

    def benchmark_inputs(self, search_cases) -> dict:
        return self.optimizer.require_benchmark_adapter().startup(search_cases, self.config.benchmark_method)

    def search_trial_budget(self, acceptance_count: int) -> int:
        return self.config.max_trials - 2 * acceptance_count * self.config.validation_repeats

    async def evolve(self, output: Path, search_cases, evaluate, record_selection, *, start: dict, search_limit: int):
        cases = {case.id: case for case in search_cases}
        evaluated = set()
        transient = set()
        batches = 0

        async def evaluate_request(message):
            nonlocal batches
            keys = message["case_ids"]
            if not isinstance(keys, list) or not keys or not all(isinstance(key, str) and key in cases for key in keys):
                raise ValueError("Optimizer asked to evaluate cases outside the frozen search set")
            batch = [cases[key] for key in keys]
            if any(case.split not in self.optimizer.evaluation_splits for case in batch):
                allowed = ", ".join(self.optimizer.evaluation_splits)
                raise ValueError(f"{self.optimizer.name} may only evaluate {allowed} cases during search")
            # Bound a single guest message. The ledger charges actual requests, including
            # baseline fills and retries, and never charges cached validation grades.
            if len(batch) > search_limit:
                raise ValueError("Optimizer batch exceeds the search budget")
            candidate = self.projection.materialize(message["candidate"])
            rows = await evaluate(candidate, batch, capture_traces=message["capture_traces"])
            if self.debug:
                batches += 1
                path = output / "feedback" / f"{batches:06d}.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as stream:
                    stream.write(canonical({"batch_id": batches, "candidate_id": candidate.id, "rows": rows}) + b"\n")
            if message.get("transient"):
                transient.add(candidate.id)
            else:
                evaluated.add(candidate.id)
            return rows

        selection = await self.execute(output, start, evaluate_request)
        candidate = self.projection.materialize(selection)
        if candidate.id not in evaluated:
            raise InfrastructureError("Optimizer selected a candidate it never evaluated")
        record_selection({
            "candidate_id": candidate.id, "component_digests": {key: digest(value) for key, value in selection.items()},
            "evaluated_candidates": len(evaluated), "transient_candidates": sorted(transient),
            "reflection_calls": self.reflection.calls,
        })
        return candidate


class EvidenceAnalysis(OptimizerHost[EvidenceConfig]):
    """Host for an optimizer that proposes a candidate from archived inputs, without Benchmark trials."""

    def plan(self) -> dict:
        start = {"seed_candidate": self.projection.seed, "parameters": self.options}
        if isinstance(self.projection, NativeProjection):
            start["targets"] = self.projection.targets
        return start

    async def propose(self, output: Path, start: dict):
        selection = await self.execute(output, start)
        return self.projection.materialize(selection)
