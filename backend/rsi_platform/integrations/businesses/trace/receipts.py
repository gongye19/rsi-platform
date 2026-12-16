"""Validate normalized business receipts independently of their HTTP connector."""
from __future__ import annotations

from dataclasses import asdict

from rsi_platform.integrations.harnesses.bundle import NativeBundle
from rsi_platform.integrations.harnesses.git_manifest import GitDelivery
from rsi_platform.protocols.model import ActivationRejected, Candidate, digest
from rsi_platform.protocols.trace import CANONICAL_TRACE_FORMAT
from rsi_platform.protocols.validation import check_fields, require


def verify_bundle_receipt(result: dict, candidate: Candidate, native_bundle: NativeBundle, request_id: str,
                          delivery: GitDelivery) -> tuple[dict, dict]:
    receipt = result.get("receipt")
    if not isinstance(receipt, dict):
        raise ActivationRejected("Missing locked runtime activation receipt")
    check_fields(receipt, {"request_id": request_id, "candidate_id": candidate.id,
                           "native_digest": candidate.native_digest, "binding": asdict(candidate.binding),
                           "runtime_lock": native_bundle.runtime_lock, **delivery.reference(candidate.id)})
    session = receipt.get("session_id")
    trace = result.get("trace")
    no_session = (isinstance(trace, dict) and trace.get("format") == CANONICAL_TRACE_FORMAT
                  and "session_id" in receipt and session is None)
    require(no_session or isinstance(session, str) and bool(session), "Missing native session")
    evidence = receipt.get("activation_evidence")
    if not isinstance(evidence, dict):
        raise ActivationRejected("Missing activation evidence")
    check_fields(evidence, {"kind": native_bundle.component.evidence, "request_id": request_id,
                            "session_id": session, "stage": native_bundle.evidence_stage,
                            "observations": native_bundle.observations(candidate.native["resource_digests"]),
                            "tree_digest": digest(candidate.native["files"])})
    require(isinstance(trace, dict) and trace.get("activation") == evidence,
            "Native resource observations are missing from the trace")
    return receipt, evidence
