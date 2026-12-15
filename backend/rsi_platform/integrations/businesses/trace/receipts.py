"""Validate normalized business receipts independently of their transport."""
from __future__ import annotations

from dataclasses import asdict

from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOL, NativeBundle
from rsi_platform.integrations.harnesses.git_manifest import GitDelivery
from rsi_platform.protocols.model import Candidate, digest
from rsi_platform.protocols.trace import CANONICAL_TRACE_FORMAT
from rsi_platform.protocols.validation import check_fields, require


def locked_receipt(result: dict, candidate: Candidate, lock: dict, request_id: str,
                   delivery: GitDelivery | None) -> tuple[dict, dict]:
    receipt = result.get("receipt")
    require(isinstance(receipt, dict), "Missing locked runtime activation receipt")
    check_fields(receipt, {"request_id": request_id, "candidate_id": candidate.id,
                           "native_digest": candidate.native_digest, "binding": asdict(candidate.binding),
                           "runtime_lock": lock})
    if delivery is not None:
        check_fields(receipt, delivery.reference(candidate.id))
    session = receipt.get("session_id")
    trace = result.get("trace")
    no_session = (isinstance(trace, dict) and trace.get("format") == CANONICAL_TRACE_FORMAT
                  and "session_id" in receipt and session is None)
    require(no_session or isinstance(session, str) and bool(session), "Missing native session")
    evidence = receipt.get("activation_evidence")
    require(isinstance(evidence, dict), "Missing activation evidence")
    return receipt, evidence


def verify_bundle_receipt(result: dict, candidate: Candidate, adapter: NativeBundle, request_id: str,
                          delivery: GitDelivery | None) -> tuple[dict, dict]:
    receipt, evidence = locked_receipt(result, candidate, adapter.lock, request_id, delivery)
    expected = {"kind": adapter.component.evidence, "request_id": request_id,
                "session_id": receipt["session_id"], "stage": adapter.evidence_stage,
                "observations": adapter.observations(candidate.native["resource_digests"])}
    if candidate.binding.protocol == BUNDLE_PROTOCOL:
        expected["tree_digest"] = digest(candidate.native["files"])
    check_fields(evidence, expected)
    trace = result.get("trace")
    require(isinstance(trace, dict) and trace.get("activation") == evidence,
            "Native resource observations are missing from the trace")
    return receipt, evidence
