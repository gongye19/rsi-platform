"""Verify the runtime identity and reconstruct a candidate at the business boundary."""
from __future__ import annotations

from dataclasses import asdict

from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOL, NativeBundle
from rsi_platform.integrations.harnesses.inventory import resource_id
from rsi_platform.protocols.model import ActivationRejected, Binding, Candidate


def runtime_identity(binding: Binding, artifact: str) -> dict:
    data = asdict(binding)
    return {**{key: data[key] for key in ("agent_id", "business_revision", "runtime_id", "family", "runtime_version")},
            "artifact_digest": artifact}


def restore_business_candidate(value: dict, identity: dict, files: dict, stage: str) -> tuple[Candidate, NativeBundle]:
    """Check a submitted candidate against the business's runtime identity and baseline files, and rebuild its edit plan."""
    try:
        binding = Binding(**value["binding"])
        artifact = identity["artifact_digest"]
        if binding.protocol != BUNDLE_PROTOCOL or runtime_identity(binding, artifact) != identity:
            raise ValueError("Candidate has a different business runtime")
        candidate = Candidate(binding, value["base_digest"], value["native"])
        if candidate.record() != value:
            raise ValueError("Candidate identity mismatch")
        selections = candidate.native["selection"]
        native_bundle = NativeBundle(binding, artifact, files, selections, [item["id"] for item in selections],
                               evidence_stage=stage)
        for item in native_bundle.grants:
            if item.id != resource_id(item.component, item.path, item.selector):
                raise ValueError("Candidate has a non-canonical resource ID")
        native_bundle.verify(candidate)
    except (TypeError, ValueError, KeyError, AttributeError) as exc:
        raise ActivationRejected("Invalid platform candidate for the business baseline") from exc
    return candidate, native_bundle
