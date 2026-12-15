import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from rsi_platform.application.releases.export import export_git
from rsi_platform.integrations.harnesses.registry import (
    SKILL_PROTOCOL,
    catalog_records,
    resolve,
)
from rsi_platform.integrations.harnesses.legacy.runtime import LocalSkillBody
from rsi_platform.integrations.harnesses.legacy.profiles import match
from rsi_platform.protocols.model import ActivationRejected, Binding, digest


class SkillMatchingTest(unittest.TestCase):
    def setUp(self):
        self.release = resolve("opencode", "2.4.6")
        self.binding = Binding("demo", "rev.1", "demo.openc", "opencode", "2.4.6", SKILL_PROTOCOL,
                               self.release.catalog_revision, "skills/fixture/SKILL.md")
        self.baseline = "---\nname: fixture\ndescription: A tested skill.\n---\nStarting text.\n"
        self.adapter = LocalSkillBody(self.binding, "0" * 64, self.baseline)

    def test_exact_catalog_and_profile_gate(self):
        self.assertEqual(len(catalog_records()), 9)
        with self.assertRaisesRegex(ValueError, "RUNTIME_VERSION_UNSUPPORTED"):
            resolve("opencode", "2.4.7")
        with self.assertRaisesRegex(ValueError, "NO_COMPATIBLE_SLOT"):
            match("skilladam", resolve("opencode", "1.18.32").component("harnesslens.opencode-components.v1"),
                  {"mode": "fixture"}, {})
        profile = match("skilladam", self.release.component(SKILL_PROTOCOL), {"mode": "fixture"}, {})
        self.assertEqual((profile.path, profile.label), ("SKILL.md", "skill"))

    def test_cannot_change_frontmatter_path_or_runtime(self):
        candidate = self.adapter.candidate("Replacement text.\n")
        self.assertEqual(self.adapter.text(candidate), "Replacement text.\n")
        for changes in (
            {"content": candidate.native["content"].replace("name: fixture", "name: altered")},
            {"path": "skills/other/SKILL.md"},
            {"runtime_lock": {**candidate.native["runtime_lock"], "artifact_digest": "1" * 64}},
            {"unexpected_file": "tool.js"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ActivationRejected):
                self.adapter.text(replace(candidate, native={**candidate.native, **changes}))

    def test_export_contains_only_bound_native_file_and_manifest(self):
        candidate = self.adapter.candidate("Replacement text.\n")
        bundle = {"format": "rsi.harness-bundle.v1", "candidate": candidate.record(), "validation": {"state": "accepted"}}
        with tempfile.TemporaryDirectory() as root:
            export = export_git({**bundle, "bundle_digest": digest(bundle)}, Path(root))
            self.assertEqual(export["files"], ["harness-bundle.json", "opencode/skills/fixture/SKILL.md"])
            self.assertEqual((Path(root) / export["files"][1]).read_text(), self.adapter.header + "Replacement text.\n")
