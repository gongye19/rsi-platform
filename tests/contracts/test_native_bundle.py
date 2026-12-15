import json
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path

from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOL, NativeBundle
from rsi_platform.integrations.harnesses.capabilities import GROUPS, group_catalog
from rsi_platform.integrations.harnesses.registry import catalog_records
from rsi_platform.integrations.harnesses.legacy.profiles import PROFILES
from rsi_platform.integrations.harnesses.runtimes import specs_for
from rsi_platform.protocols.model import ActivationRejected, Binding, digest


def binding(family="opencode", version="2.4.6"):
    specs = specs_for(family, version)
    return Binding("demo", "v1", "invoice", family, version, BUNDLE_PROTOCOL,
                   digest([asdict(spec) for spec in specs]), "invoice")


def grant(identifier, component, path, *, selector=None, label="prompt", writable=True, **options):
    return {"id": identifier, "component": component, "path": path, "projection": f"{identifier}.md",
            "selector": selector or [], "label": label, "writable": writable, **options}


class NativeBundleTest(unittest.TestCase):
    def test_catalog_contracts_are_distinct_from_legacy(self):
        self.assertEqual(len(PROFILES), 14)
        for release in catalog_records():
            specs = specs_for(release["family"], release["version"])
            names = {spec.component for spec in specs}
            if release["family"] == "opencode":
                self.assertEqual(len(names), 16)
            elif release["version"] == "0.2.2-rc.5":
                self.assertIn("tool_executor", names)
                self.assertNotIn("agent_preset", names)
            elif release["family"] == "dsh":
                self.assertIn("tool_registry", names)
                self.assertIn("agent_preset", names)
            else:
                self.assertEqual(release["family"], "claude-code")
                self.assertEqual(set(group_catalog(names)), set(GROUPS))
                self.assertTrue(all(row["components"] for row in group_catalog(names).values()))
            self.assertNotEqual(binding(release["family"], release["version"]).catalog_revision, release["catalog_revision"])

    def test_merges_disjoint_selectors_without_touching_other_native_values(self):
        path = "project/opencode.json"
        files = {path: '{"agents":{"invoice":{"system":"original","description":"before","mode":"primary"}}}',
                 "project/AGENTS.md": "Locked rules"}
        entries = [
            grant("prompt", "system_prompt", path, selector=["agents", "invoice", "system"]),
            grant("desc", "agent_definitions", path, selector=["agents", "invoice", "description"]),
        ]
        adapter = NativeBundle(binding(), "1" * 64, files, entries, ["prompt", "desc"],
                               PROFILES["ahe"].for_bundle(), {})
        candidate = adapter.candidate_files({"prompt.md": "updated", "desc.md": "revised"})
        effective = json.loads(candidate.native["files"][path])
        self.assertEqual(effective["agents"]["invoice"], {"system": "updated", "description": "revised", "mode": "primary"})
        self.assertEqual(candidate.native["files"]["project/AGENTS.md"], files["project/AGENTS.md"])
        adapter.verify(candidate)
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "native"
            adapter.materialize(candidate, workspace)
            self.assertEqual(adapter.observe(workspace), candidate.native["resource_digests"])
        changed = {**candidate.native["files"], "project/AGENTS.md": "Unauthorized"}
        with self.assertRaises(ActivationRejected):
            adapter.verify(replace(candidate, native={**candidate.native, "files": changed}))

    def test_cordis_replaces_field_and_preserves_whole_row(self):
        path = "cordis.patch.yml"
        files = {path: "- id: system-prompt\n  config:\n    personaPrefix: old\n    personaSuffix: frozen\n"}
        entries = [grant("persona", "system-prompt.personaPrefix", path, selector=["system-prompt", "config", "personaPrefix"])]
        adapter = NativeBundle(binding("dsh", "0.2.2-rc.5"), "1"*64, files, entries, ["persona"],
                               PROFILES["gepa"].for_bundle(), {})
        candidate = adapter.candidate_files({"persona.md": "new"})
        self.assertEqual(json.loads(candidate.native["files"][path]), [
            {"id": "system-prompt", "config": {"personaPrefix": "new", "personaSuffix": "frozen"}}])
        adapter.verify(candidate)

    def test_markdown_body_and_frontmatter_are_separate_resources(self):
        path = "project/.opencode/agents/invoice.md"
        files = {path: "---\nname: invoice\nmode: primary\ndescription: before\n---\nOriginal\n"}
        entries = [
            grant("prompt", "system_prompt", path, selector=["body"]),
            grant("desc", "agent_definitions", path, selector=["frontmatter", "description"], writable=False, label="config"),
        ]
        adapter = NativeBundle(binding(), "1" * 64, files, entries, ["prompt", "desc"],
                               PROFILES["opro"].for_bundle(), {})
        candidate = adapter.candidate_files({"prompt.md": "New\n", "desc.md": "before"})
        self.assertEqual(candidate.native["files"][path], files[path].replace("Original", "New"))
        with self.assertRaisesRegex(ValueError, "OPERATION_NOT_ALLOWED"):
            adapter.candidate_files({"prompt.md": "New", "desc.md": "outside scope"})

    def test_tool_permissions_need_business_enumerated_choices(self):
        path = "project/opencode.json"
        files = {path: '{"permissions":[{"action":"read","resource":"*","effect":"deny"}]}'}
        selector = ["permissions", "0", "effect"]
        entry = grant("access", "tool_availability", path, selector=selector)
        with self.assertRaisesRegex(ValueError, "enumerate"):
            NativeBundle(binding(), "1" * 64, files, [entry], ["access"], PROFILES["adas"].for_bundle(), {})
        adapter = NativeBundle(binding(), "1" * 64, files, [{**entry, "choices": ["ask", "deny"]}], ["access"],
                               PROFILES["adas"].for_bundle(), {})
        with self.assertRaisesRegex(ValueError, "business choices"):
            adapter.candidate_files({"access.md": "allow"})
        candidate = adapter.candidate_files({"access.md": "ask"})
        self.assertEqual(json.loads(candidate.native["files"][path])["permissions"][0],
                         {"action": "read", "resource": "*", "effect": "ask"})

    def test_resource_label_cannot_turn_rules_into_a_skill_or_code_into_a_prompt(self):
        cases = [("skilladam", "skill", "instructions_rules", "project/AGENTS.md"),
                 ("opro", "prompt", "plugin_tool_system", "project/plugins/invoice/index.ts")]
        for method, label, component, path in cases:
            with self.subTest(method=method), self.assertRaisesRegex(ValueError, "NO_COMPATIBLE_SLOT"):
                NativeBundle(binding(), "1" * 64, {path: "Original"},
                             [grant("slot", component, path, label=label)], ["slot"], PROFILES[method].for_bundle(), {})

    def test_native_file_aliases_are_rejected_before_checkout(self):
        path = "project/AGENTS.md"
        with self.assertRaisesRegex(ValueError, "paths overlap"):
            NativeBundle(binding(), "1" * 64, {path: "Original", "project/agents.md": "Alias"},
                         [grant("rules", "instructions_rules", path)], ["rules"], PROFILES["opro"].for_bundle(), {})
