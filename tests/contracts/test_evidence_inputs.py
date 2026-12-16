import json
import tempfile
import unittest
from pathlib import Path

from rsi_platform.integrations.inputs import load_input_snapshot
from rsi_platform.protocols.model import digest


class EvidenceSnapshotTest(unittest.TestCase):
    def test_content_identity_and_isolation(self):
        document = {"schema": "rsi.evidence.v1", "kind": "expert_guidance", "items": [{"rule": "Check totals"}]}
        with tempfile.TemporaryDirectory() as output:
            directory = Path(output)
            (directory / "expert.json").write_text(json.dumps(document), encoding="utf-8")
            reg = {"kind": "expert_guidance", "source": {"path": "expert.json"}}
            snapshot = load_input_snapshot("experts@v1", reg, directory)
            self.assertEqual(snapshot.digest, digest(document))
            snapshot.item(0)["rule"] = "tampered"
            self.assertEqual(snapshot.item(0)["rule"], "Check totals")
            self.assertEqual(snapshot.document(), document)
            with self.assertRaisesRegex(ValueError, "expected digest"):
                load_input_snapshot("experts@v1", {**reg, "expected_digest": "0" * 64}, directory)
            with self.assertRaisesRegex(ValueError, "registered kind"):
                load_input_snapshot("experts@v1", {**reg, "kind": "trace"}, directory)
            with self.assertRaisesRegex(ValueError, "Unsupported evidence adapter"):
                load_input_snapshot("experts@v1", {**reg, "source": {"adapter": "unsupported@v1", "path": "expert.json"}}, directory)


    def test_trace_items_require_normalized_business_records(self):
        with tempfile.TemporaryDirectory() as output:
            directory = Path(output)
            path = directory / "trace.json"
            path.write_text(json.dumps({"schema": "rsi.evidence.v1", "kind": "trace", "items": [{"request_id": "x"}]}),
                            encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Archived Trace evidence requires"):
                load_input_snapshot("trace@v1", {"kind": "trace", "source": {"path": path.name}}, directory)
