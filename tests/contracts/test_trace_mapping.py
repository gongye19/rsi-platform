"""Protect the common business record and its GEPA projection."""
import copy
import json
import unittest
from base64 import b64decode
from hashlib import sha256
from pathlib import Path

from rsi_platform.integrations.businesses.http_runner import scoring_output
from rsi_platform.integrations.businesses.trace.mapping import normalize_terminal
from rsi_platform.integrations.businesses.trace.opencode import _body
from rsi_platform.integrations.optimizers.plugins.gepa.trace import component_feedback
from rsi_platform.protocols.model import Binding, Candidate, canonical
from rsi_platform.protocols.trace import CANONICAL_TRACE_FORMAT, COVERAGE, TRACE_FORMAT, timestamp, validate_trace


def normalized_example():
    root = Path(__file__).resolve().parents[2]
    return json.loads((root / "docs/external/business-trace-v2.example.json").read_bytes())


class TraceMappingTest(unittest.TestCase):
    def test_normalized_example_and_gepa_component_evidence(self):
        record = normalized_example()
        trace = record["trace"]
        validate_trace(trace, record["request_id"], receipt=record["receipt"])
        item, = trace["attachments"]
        report = b64decode(item["content_b64"], validate=True)
        self.assertEqual((len(report), sha256(report).hexdigest()), (item["size_bytes"], item["sha256"]))
        self.assertEqual(json.loads(report)["amount_payable"], "USD 14.65")
        self.assertEqual(scoring_output(record["output"], trace, {}), "USD 14.65")
        resource, = record["receipt"]["activation_evidence"]["observations"]
        projected = component_feedback(record)
        self.assertEqual(set(projected), {resource})
        self.assertIn("harness.used", {event["type"] for event in projected[resource]})
        self.assertTrue(any(event["data"].get("target") == "invoice_lookup" for event in projected[resource]))

    def test_resource_use_requires_the_observed_id_kind_and_digest(self):
        for field, value in (("resource_id", None), ("resource_id", "other"), ("kind", "other"),
                             ("digest", "a" * 64), ("digest", "bad"), ("call_id", [])):
            record = normalized_example()
            trace = record["trace"]
            data = next(event["data"] for event in trace["events"] if event["type"] == "harness.used")
            if value is None:
                del data[field]
            else:
                data[field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                validate_trace(trace, record["request_id"], receipt=record["receipt"])
            if field == "digest" and value == "bad":
                trace.pop("activation")
                with self.assertRaisesRegex(ValueError, "digest"):
                    validate_trace(trace, record["request_id"], receipt=None)

    def test_unpaired_call_and_missing_attachment_are_rejected(self):
        record = normalized_example()
        trace = record["trace"]
        unpaired = copy.deepcopy(trace)
        unpaired["events"].remove(next(event for event in unpaired["events"] if event["type"] == "call.result"))
        with self.assertRaisesRegex(ValueError, "Unpaired"):
            validate_trace(unpaired, record["request_id"], receipt=record["receipt"])
        trace["attachments"] = []
        with self.assertRaisesRegex(ValueError, "Unknown artifact in trace event"):
            validate_trace(trace, record["request_id"], receipt=record["receipt"])

    def test_direct_v2_source_can_use_runtime_started_identity(self):
        record = normalized_example()
        trace, receipt = record["trace"], record["receipt"]
        span = next(item for item in trace["spans"] if item["kind"] == "runtime")
        span.pop("attributes", None)
        started, = [event for event in trace["events"] if event["type"] == "runtime.started"]
        self.assertEqual(started["span_id"], span["span_id"])
        validate_trace(trace, record["request_id"], receipt=receipt)
        started["data"]["candidate_id"] = "other"
        with self.assertRaisesRegex(ValueError, "activated runtime session"):
            validate_trace(trace, record["request_id"], receipt=receipt)

    def test_v1_trace_mapping_preserves_real_tool_failure(self):
        record = normalized_example()
        trace = record["trace"]
        trace["format"] = TRACE_FORMAT
        trace["events"] = []
        trace["coverage"] = {category: {"status": "captured"} for category in COVERAGE}
        session = record["receipt"]["session_id"]
        runtime = next(span for span in trace["spans"] if span["kind"] == "runtime")
        started = int(timestamp(runtime["started_at"]).timestamp() * 1000)
        raw = canonical({"type": "tool_use", "part": {
            "sessionID": session, "callID": "native-1", "tool": "invoice_lookup",
            "state": {"status": "error", "input": {"invoice_id": "demo-1"},
                      "error": "database unavailable", "time": {"start": started, "end": started + 10}},
        }}) + b"\n"
        blob = sha256(raw).hexdigest()
        trace["attachments"] = [{"artifact_id": "opencode-events", "sha256": blob}]
        record["output"] = '{"answer":"暂时无法检索"}'
        record["output_media_type"] = "application/json"
        candidate = Candidate(Binding(**record["receipt"]["binding"]), "base", {})
        mapped = normalize_terminal(record, {blob: raw}, candidate)
        self.assertEqual(mapped["trace"]["format"], CANONICAL_TRACE_FORMAT)
        self.assertEqual(mapped["output"]["content"]["value"]["answer"], "暂时无法检索")
        runtime_event, request, result = mapped["trace"]["events"]
        self.assertEqual(runtime_event["type"], "runtime.started")
        self.assertEqual(runtime_event["data"]["runtime_version"], candidate.binding.runtime_version)
        self.assertEqual(request["data"]["input"]["value"], {"invoice_id": "demo-1"})
        self.assertEqual(result["data"]["error"]["message"], "database unavailable")
        self.assertEqual(result["data"]["state"], "failed")
        self.assertEqual(mapped["trace"]["coverage"]["model"]["status"], "partial")

    def test_provider_nulls_do_not_break_the_model_reply(self):
        reply, finish = _body({"choices": [{"message": {"content": "ok", "tool_calls": None}, "finish_reason": "stop"},
                                           {"delta": None, "message": None}]})
        self.assertEqual((reply, finish), ({"text": "ok", "tool_calls": []}, "stop"))

    def test_rejected_v2_record_keeps_the_reason_it_was_rejected(self):
        raw = normalized_example()
        rejected = normalize_terminal(raw, {}, None, mapping_error="Failed normalized run contains a final output")
        self.assertEqual(rejected["trace"]["extensions"]["rsi.source"]["mapping_error"],
                         "Failed normalized run contains a final output")
        self.assertIs(normalize_terminal(raw, {}, None), raw)

