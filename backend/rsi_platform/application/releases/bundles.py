"""The immutable identity of an accepted Harness candidate."""

from rsi_platform.protocols.model import Binding, Candidate, digest

HARNESS_BUNDLE_FORMAT = "rsi.harness-bundle.v1"
LOCAL_HARNESS_BUNDLE_FORMAT = "rsi.harness-bundle.v2"


def accepted_candidate(bundle: dict) -> Candidate:
    payload = {key: value for key, value in bundle.items() if key != "bundle_digest"}
    if (payload.get("format") not in {HARNESS_BUNDLE_FORMAT, LOCAL_HARNESS_BUNDLE_FORMAT}
            or bundle.get("bundle_digest") != digest(payload)
            or payload["validation"]["state"] != "accepted"):
        raise ValueError("Expected an intact accepted harness bundle")
    record = payload["candidate"]
    candidate = Candidate(Binding(**record["binding"]), record["base_digest"], record["native"])
    if candidate.record() != record:
        raise ValueError("Candidate identity or native digest does not match its bundle")
    return candidate
