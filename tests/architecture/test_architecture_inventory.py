import tempfile
from unittest.mock import patch
from rsi_platform.integrations.harnesses.documents import parse_document
import unittest
from dataclasses import replace
from pathlib import Path

from rsi_platform.integrations.harnesses.activation import (
    restore_business_candidate,
    runtime_identity,
)
from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOL, NativeBundle
from rsi_platform.integrations.harnesses.inventory import (
    compile_edit_plan,
    discover_resources,
    inventory_record,
    indexed_resources,
    resource_id,
)
from rsi_platform.integrations.harnesses.projection import Projection, Resource
from rsi_platform.integrations.harnesses.runtimes import catalog_revision
from rsi_platform.protocols.model import ActivationRejected, Binding, digest


def binding(family="opencode", version="2.5.1"):
    return Binding("invoices", "live.v1", "invoice", family, version, BUNDLE_PROTOCOL,
                   catalog_revision(family, version), "experiment")


class ArchitectureInventoryTest(unittest.TestCase):
    artifact = "3" * 64
    files = {"project/AGENTS.md": "Rules", "skills/invoice/SKILL.md": "Invoice skill",
             "project/opencode.json": '{"agents":{"invoice":{"description":"Agent","system":"System"}}}'}

    def test_numeric_agent_name_is_an_object_key_and_index_parses_the_file_once(self):
        owner = binding(version="1.18.32")
        path = "project/opencode.json"
        files = {path: '{"agent":{"123":{"prompt":"test","description":"name","steps":3}}}'}
        found = discover_resources(owner.family, owner.runtime_version, files)
        index = [dict(path=row.path, component=row.component, selector=list(row.selector)) for row in found.values()]
        self.assertEqual(len(index), 3)
        with patch("rsi_platform.integrations.harnesses.inventory.parse_document", wraps=parse_document) as parse:
            self.assertEqual(indexed_resources(owner.family, owner.runtime_version, files, index), found)
            parse.assert_called_once()
        key = resource_id("system_prompt", path, ("agent", "123", "prompt"))
        item, = compile_edit_plan(owner, files, {"targets": [{"id": key}]}, native_paths=False)
        self.assertEqual(item["id"], key)

    def test_one_business_baseline_supports_independent_platform_selections(self):
        owner = binding()
        facts = runtime_identity(owner, self.artifact)
        files = self.files
        found = inventory_record(owner, files)
        self.assertIn("mcp_servers", found["components"])
        self.assertEqual(found["components"]["mcp_servers"], [])
        targets = [("instructions_rules", "project/AGENTS.md"), ("skills", "skills/invoice/SKILL.md")]
        for component, path in targets:
            with self.subTest(component=component):
                chosen = resource_id(component, path)
                plan = compile_edit_plan(owner, files, {"targets": [{"id": chosen}]}, native_paths=False)
                bundle = NativeBundle(owner, self.artifact, files, plan, [chosen], evidence_stage="fixture")
                candidate = bundle.candidate_files({plan[0]["projection"]: "Changed"})
                accepted, receiver = restore_business_candidate(candidate.record(), facts, self.files, "fixture")
                self.assertEqual(accepted, candidate)
                self.assertEqual({key for key in files if candidate.native["files"][key] != files[key]}, {path})
                with tempfile.TemporaryDirectory() as temp:
                    tree = Path(temp) / "native"
                    receiver.materialize(candidate, tree)
                    self.assertEqual(receiver.observe_tree(tree, candidate), digest(candidate.native["files"]))
                    (tree / "project/opencode.json").write_text("{}")
                    self.assertNotEqual(receiver.observe_tree(tree, candidate), digest(candidate.native["files"]))
                changed = {**candidate.native["files"], "project/opencode.json": "{}"}
                tampered = replace(candidate, native={**candidate.native, "files": changed})
                with self.assertRaises(ActivationRejected):
                    restore_business_candidate(tampered.record(), facts, files, "fixture")

    def test_exact_version_drives_json_selectors(self):
        old = {"project/opencode.json": '{"agent":{"invoice":{"prompt":"old"}}}'}
        oc1 = discover_resources("opencode", "1.18.32", old)
        self.assertIn(resource_id("system_prompt", "project/opencode.json", ("agent", "invoice", "prompt")), oc1)
        self.assertNotIn("system_prompt", {item.component for item in discover_resources("opencode", "2.5.1", old).values()})

    def test_indexed_configuration_selection_requires_current_baseline(self):
        files = {"project/opencode.json": '{"permissions":[{"action":"read","effect":"deny"}]}'}
        location = resource_id("tool_availability", "project/opencode.json", ("permissions", "0", "effect"))
        selection = {"targets": [{"id": location, "choices": ["deny", "ask"]}]}
        with self.assertRaisesRegex(ValueError, "require the baseline_digest"):
            compile_edit_plan(binding(), files, selection, native_paths=False)
        with self.assertRaisesRegex(ValueError, "NATIVE_BASELINE_DRIFT"):
            compile_edit_plan(binding(), files, {**selection, "baseline_digest": "stale"}, native_paths=False)
        plan = compile_edit_plan(binding(), files, {**selection, "baseline_digest": digest(files)}, native_paths=False)
        self.assertEqual(plan[0]["choices"], ["deny", "ask"])

    def test_editing_scope_keeps_read_only_siblings_of_the_same_role(self):
        resources = (Resource("first.md", "prompt", "Writable", True), Resource("second.md", "prompt", "Frozen", False))
        projection = Projection(resources)
        projection.check({**projection.baseline, "first.md": "Edit"})
        with self.assertRaisesRegex(ValueError, "OPERATION_NOT_ALLOWED: second.md"):
            projection.check({**projection.baseline, "second.md": "Edit"})
