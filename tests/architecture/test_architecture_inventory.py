import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import Mock

from rsi_platform.application.bootstrap.baseline import native_snapshot
from rsi_platform.integrations.harnesses.activation import (
    restore_business_candidate,
    runtime_identity,
)
from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOL, NativeBundle
from rsi_platform.integrations.harnesses.inventory import (
    compile_edit_plan,
    discover_resources,
    inventory_record,
    resource_id,
)
from rsi_platform.integrations.harnesses.legacy.profiles import PROFILES
from rsi_platform.integrations.harnesses.projection import Projection, Resource
from rsi_platform.integrations.harnesses.runtimes import specs_for
from rsi_platform.protocols.model import ActivationRejected, Binding, digest


def binding(family="opencode", version="2.4.6"):
    return Binding("invoices", "live.v1", "invoice", family, version, BUNDLE_PROTOCOL,
                   digest([asdict(spec) for spec in specs_for(family, version)]), "experiment")


class ArchitectureInventoryTest(unittest.TestCase):
    artifact = "3" * 64
    files = {"project/AGENTS.md": "Rules", "skills/invoice/SKILL.md": "Invoice skill",
             "project/opencode.json": '{"agents":{"invoice":{"description":"Agent","system":"System"}}}'}

    def test_one_business_baseline_supports_independent_platform_selections(self):
        owner = binding()
        facts = runtime_identity(owner, self.artifact)
        service = Mock()
        service.capabilities.return_value = {"runtime": facts, "evidence_stage": "fixture",
                                        "baseline": {"files": self.files, "digest": digest(self.files)},
                                        "grants": [{"id": "remote-picked", "component": "skills"}]}
        files = native_snapshot(service, owner, self.artifact, 5, "fixture")
        found = inventory_record(owner, files)
        self.assertIn("mcp_servers", found["components"])
        self.assertEqual(found["components"]["mcp_servers"], [])
        targets = [("opro", "instructions_rules", "project/AGENTS.md"), ("skilladam", "skills", "skills/invoice/SKILL.md")]
        for method, component, path in targets:
            with self.subTest(method=method):
                profile = PROFILES[method].for_bundle()
                chosen = resource_id(component, path)
                plan = compile_edit_plan(owner, files, {"targets": [{"id": chosen}]}, profile)
                bundle = NativeBundle(owner, self.artifact, files, plan, [chosen], profile, {}, evidence_stage="fixture")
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

    def test_exact_version_drives_json_and_cordis_selectors(self):
        old = {"project/opencode.json": '{"agent":{"invoice":{"prompt":"old"}}}'}
        oc1 = discover_resources("opencode", "1.18.32", old)
        self.assertIn(resource_id("system_prompt", "project/opencode.json", ("agent", "invoice", "prompt")), oc1)
        self.assertNotIn("system_prompt", {item.component for item in discover_resources("opencode", "2.4.6", old).values()})
        rows = {"cordis.patch.yml": '[{"id":"tool-executor-native","disabled":false},'
                                    '{"id":"tool-registry-native","disabled":false}]'}
        rc = discover_resources("dsh", "0.2.2-rc.5", rows)
        alpha = discover_resources("dsh", "0.2.3-alpha.4", rows)
        self.assertEqual({item.component for item in rc.values()}, {"tool_executor"})
        self.assertEqual({item.component for item in alpha.values()}, {"tool_registry"})

    def test_indexed_configuration_selection_requires_current_baseline(self):
        files = {"project/opencode.json": '{"permissions":[{"action":"read","effect":"deny"}]}'}
        location = resource_id("tool_availability", "project/opencode.json", ("permissions", "0", "effect"))
        selection = {"targets": [{"id": location, "choices": ["deny", "ask"]}]}
        with self.assertRaisesRegex(ValueError, "require the baseline_digest"):
            compile_edit_plan(binding(), files, selection, PROFILES["adas"])
        with self.assertRaisesRegex(ValueError, "NATIVE_BASELINE_DRIFT"):
            compile_edit_plan(binding(), files, {**selection, "baseline_digest": "stale"}, PROFILES["adas"])
        plan = compile_edit_plan(binding(), files, {**selection, "baseline_digest": digest(files)}, PROFILES["adas"])
        self.assertEqual(plan[0]["choices"], ["deny", "ask"])

    def test_editing_scope_keeps_read_only_siblings_of_the_same_role(self):
        resources = (Resource("first.md", "prompt", "Writable", True), Resource("second.md", "prompt", "Frozen", False))
        projection = Projection(resources, PROFILES["adas"], {})
        projection.check({**projection.baseline, "first.md": "Edit"})
        with self.assertRaisesRegex(ValueError, "OPERATION_NOT_ALLOWED: second.md"):
            projection.check({**projection.baseline, "second.md": "Edit"})

    def test_historical_evo_harness_plan_keeps_config_role_on_read_only_rules(self):
        owner = binding()
        profile = PROFILES["evo_harness"].for_bundle()
        rules = resource_id("instructions_rules", "project/AGENTS.md")
        skill = resource_id("skills", "skills/invoice/SKILL.md")
        selection = {"targets": [{"id": rules, "writable": False}, {"id": skill}]}
        plan = compile_edit_plan(owner, self.files, selection, profile)
        self.assertEqual([(item["id"], item["label"]) for item in plan], [(rules, "config"), (skill, "skill")])
        bundle = NativeBundle(owner, self.artifact, self.files, plan, [rules, skill], profile, {},
                              evidence_stage="fixture")
        proposed = {**bundle.projection.baseline, "skills/invoice/SKILL.md": "Updated skill"}
        self.assertEqual(bundle.candidate_files(proposed).native["files"],
                         {**self.files, "skills/invoice/SKILL.md": "Updated skill"})
