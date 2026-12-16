import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOL, NativeBundle
from rsi_platform.integrations.harnesses.capabilities import GROUPS, group_catalog
from rsi_platform.integrations.harnesses.runtime_releases import catalog_records
from rsi_platform.integrations.harnesses.documents import parse_document, split_skill_document
from rsi_platform.integrations.harnesses.inventory import compile_edit_plan, discover_resources
from rsi_platform.integrations.harnesses.repository import bundle_paths_for, checkout_paths_for
from rsi_platform.integrations.harnesses.runtimes import catalog_revision, specs_for
from rsi_platform.integrations.harnesses.native_files import checked_files, decode_native_file
from rsi_platform.integrations.harnesses.selectors import matches_path, matches_spec
from rsi_platform.protocols.model import ActivationRejected, Binding, digest


def binding(family="opencode", version="2.5.1"):
    return Binding("demo", "v1", "invoice", family, version, BUNDLE_PROTOCOL,
                   catalog_revision(family, version), "invoice")


def grant(identifier, component, path, *, selector=None, label="prompt", writable=True, **options):
    return {"id": identifier, "component": component, "path": path, "projection": f"{identifier}.md",
            "selector": selector or [], "label": label, "writable": writable, **options}


class NativeBundleTest(unittest.TestCase):
    def test_catalog_lists_the_component_set_of_each_runtime(self):
        for release in catalog_records():
            specs = specs_for(release["family"], release["version"])
            names = {spec.component for spec in specs}
            self.assertEqual(len(names), 16)
            self.assertEqual(set(group_catalog(names)), set(GROUPS))
            self.assertTrue(all(row["components"] for row in group_catalog(names).values()))

    def test_merges_disjoint_selectors_without_touching_other_native_values(self):
        path = "project/opencode.json"
        files = {path: '{"agents":{"invoice":{"system":"original","description":"before","mode":"primary"}}}',
                 "project/AGENTS.md": "Locked rules"}
        entries = [
            grant("prompt", "system_prompt", path, selector=["agents", "invoice", "system"]),
            grant("desc", "agent_definitions", path, selector=["agents", "invoice", "description"]),
        ]
        native_bundle = NativeBundle(binding(), "1" * 64, files, entries, ["prompt", "desc"])
        candidate = native_bundle.candidate_files({"prompt.md": "updated", "desc.md": "revised"})
        effective = json.loads(candidate.native["files"][path])
        self.assertEqual(effective["agents"]["invoice"], {"system": "updated", "description": "revised", "mode": "primary"})
        self.assertEqual(candidate.native["files"]["project/AGENTS.md"], files["project/AGENTS.md"])
        native_bundle.verify(candidate)
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "native"
            native_bundle.materialize(candidate, workspace)
            self.assertEqual(native_bundle.observe(workspace), candidate.native["resource_digests"])
        changed = {**candidate.native["files"], "project/AGENTS.md": "Unauthorized"}
        with self.assertRaises(ActivationRejected):
            native_bundle.verify(replace(candidate, native={**candidate.native, "files": changed}))

    def test_markdown_body_and_frontmatter_are_separate_resources(self):
        path = "project/.opencode/agents/invoice.md"
        files = {path: "---\nname: invoice\nmode: primary\ndescription: before\n---\nOriginal\n"}
        entries = [
            grant("prompt", "system_prompt", path, selector=["body"]),
            grant("desc", "agent_definitions", path, selector=["frontmatter", "description"], writable=False, label="config"),
        ]
        native_bundle = NativeBundle(binding(), "1" * 64, files, entries, ["prompt", "desc"])
        candidate = native_bundle.candidate_files({"prompt.md": "New\n", "desc.md": "before"})
        self.assertEqual(candidate.native["files"][path], files[path].replace("Original", "New"))
        with self.assertRaisesRegex(ValueError, "OPERATION_NOT_ALLOWED"):
            native_bundle.candidate_files({"prompt.md": "New", "desc.md": "outside scope"})

    def test_tool_permissions_need_business_enumerated_choices(self):
        path = "project/opencode.json"
        files = {path: '{"permissions":[{"action":"read","resource":"*","effect":"deny"}]}'}
        selector = ["permissions", "0", "effect"]
        entry = grant("access", "tool_availability", path, selector=selector)
        with self.assertRaisesRegex(ValueError, "enumerate"):
            NativeBundle(binding(), "1" * 64, files, [entry], ["access"])
        native_bundle = NativeBundle(binding(), "1" * 64, files, [{**entry, "choices": ["ask", "deny"]}], ["access"])
        with self.assertRaisesRegex(ValueError, "business choices"):
            native_bundle.candidate_files({"access.md": "allow"})
        candidate = native_bundle.candidate_files({"access.md": "ask"})
        self.assertEqual(json.loads(candidate.native["files"][path])["permissions"][0],
                         {"action": "read", "resource": "*", "effect": "ask"})

    def test_native_file_aliases_are_rejected_before_checkout(self):
        path = "project/AGENTS.md"
        with self.assertRaisesRegex(ValueError, "paths overlap"):
            NativeBundle(binding(), "1" * 64, {path: "Original", "project/agents.md": "Alias"},
                         [grant("rules", "instructions_rules", path)], ["rules"])

    def test_jsonc_field_edit_keeps_the_owners_comments_and_layout(self):
        path = "project/opencode.jsonc"
        original = """{
  // Reviewed by the invoice team.
  "agents": {"invoice": {"system": "original // not a comment", "steps": 5,}, /* frozen */ "other": {"system": "x"},},
}
"""
        entries = [grant("prompt", "system_prompt", path, selector=["agents", "invoice", "system"])]
        native_bundle = NativeBundle(binding(), "1" * 64, {path: original}, entries, ["prompt"])
        candidate = native_bundle.candidate_files({"prompt.md": 'updated "rule"'})
        self.assertEqual(candidate.native["files"][path],
                         original.replace('"original // not a comment"', '"updated \\"rule\\""'))
        native_bundle.verify(candidate)
        self.assertEqual(native_bundle.baseline_candidate().native["files"][path], original)

    def test_plain_json_edit_keeps_the_canonical_form_of_recorded_candidates(self):
        path = "project/opencode.json"
        entries = [grant("prompt", "system_prompt", path, selector=["agents", "invoice", "system"])]
        native_bundle = NativeBundle(binding(), "1" * 64, {path: '{\n  "agents": {"invoice": {"system": "original"}}\n}\n'},
                                     entries, ["prompt"])
        self.assertEqual(native_bundle.candidate_files({"prompt.md": "updated"}).native["files"][path],
                         '{"agents":{"invoice":{"system":"updated"}}}\n')

    def test_configuration_aliases_are_declared_by_the_runtime_mapping(self):
        aliases = {"project/opencode.jsonc", "project/.opencode/opencode.json", "project/.opencode/opencode.jsonc"}
        configs = [spec for spec in specs_for("opencode", "2.5.1") if spec.location == "project/opencode.json"]
        self.assertTrue(configs)
        self.assertTrue(all(set(spec.aliases) == aliases for spec in configs))
        self.assertFalse(any(spec.aliases for spec in specs_for("opencode", "2.5.1") if spec.location != "project/opencode.json"))
        self.assertFalse(matches_path("project/opencode.json", "project/opencode.jsonc", directory=False))
        self.assertTrue(all(matches_spec(configs[0], path) for path in aliases | {"project/opencode.json"}))

    def test_rejected_files_are_named_with_the_reason(self):
        for files, message in (
            ({"project/my notes.md": "x"}, r"safe literal relative file path, got 'project/my notes.md'"),
            ({"project/AGENTS.md": "x", "project/agents.md": "y"}, r"project/AGENTS.md and project/agents.md"),
            ({"project/tools": "x", "project/tools/a.ts": "y"}, r"project/tools is both a file and a directory of project/tools/a.ts"),
            ({"project/data.txt": "x" * 70_000}, r"70000 bytes, above the 65536-byte limit: project/data.txt"),
            ({"project/blob.bin": "a\0b"}, r"without NUL characters: project/blob.bin"),
        ):
            with self.subTest(files=sorted(files)), self.assertRaisesRegex(ValueError, message):
                checked_files(files)
        with self.assertRaisesRegex(ValueError, "must be UTF-8 text, not binary: project/.DS_Store"):
            decode_native_file("project/.DS_Store", b"\x00\x01\xff\xfe")

    def test_checkout_paths_map_back_to_the_same_bundle_paths_or_are_refused(self):
        runtime = {"family": "opencode", "version": "2.5.1"}
        paths = ["project/AGENTS.md", "project/.opencode/agents/audit.md", "skills/invoice/SKILL.md"]
        stored = checkout_paths_for(paths, runtime)
        self.assertEqual(stored["project/AGENTS.md"], "AGENTS.md")
        self.assertEqual(bundle_paths_for(stored.values(), runtime), stored)
        with self.assertRaisesRegex(ValueError, "project/skills/a/SKILL.md would be stored as skills/a/SKILL.md"):
            checkout_paths_for(["project/skills/a/SKILL.md"], runtime)
        with self.assertRaisesRegex(ValueError, "must be under project/ or one of skills/: notes/a.md"):
            checkout_paths_for(["notes/a.md"], runtime)

    def test_frontmatter_is_split_by_one_rule_for_parsing_and_for_skill_bodies(self):
        skill = "---\nname: invoice\ndescription: |\n  Totals.\n  ---\n  Still the description.\n---\nBody\n"
        header, body = split_skill_document("skills/invoice/SKILL.md", skill)
        self.assertEqual((header + body, body), (skill, "Body\n"))
        self.assertEqual(parse_document(skill, "markdown")["body"], body)
        with self.assertRaisesRegex(ValueError, "requires valid native frontmatter"):
            split_skill_document("skills/invoice/SKILL.md", "---\nname: invoice\n---\nBody\n")
        with self.assertRaisesRegex(ValueError, "Invalid native markdown configuration"):
            parse_document("---\nupdated: 2026-12-01\n---\nBody\n", "markdown")
        with self.assertRaisesRegex(ValueError, "project/.opencode/agents/a.md: Invalid native markdown"):
            discover_resources("opencode", "2.5.1", {"project/.opencode/agents/a.md": "---\nupdated: 2026-12-01\n---\nBody\n"})

    def test_two_resources_cannot_share_one_projected_name(self):
        files = {"skills/foo/SKILL.md": "---\nname: foo\ndescription: d\n---\nA",
                 "project/.opencode/skills/foo/SKILL.md": "---\nname: foo\ndescription: d\n---\nB"}
        targets = [{"id": f"skills:{path}"} for path in files]
        with self.assertRaisesRegex(ValueError, "would both be shown to the optimizer as skills/foo/SKILL.md"):
            compile_edit_plan(binding("opencode", "1.18.32"), files, {"targets": targets}, native_paths=False)

