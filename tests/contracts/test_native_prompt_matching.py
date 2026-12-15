import json
import unittest
from dataclasses import replace

from rsi_platform.integrations.businesses.connectors.http import LockedBusiness
from rsi_platform.infrastructure.http import JsonHttp
from rsi_platform.application.releases.export import locked_git_path
from rsi_platform.integrations.harnesses.registry import (
    AGENT_PROMPT_PROTOCOL,
    PERSONA_PROTOCOL,
    PERSONA_SLOT,
    RULES_PROTOCOL,
    RULES_SLOT,
    SKILL_PROTOCOL,
    resolve,
)
from rsi_platform.integrations.harnesses.legacy.runtime import NativePrompt
from rsi_platform.integrations.harnesses.legacy.profiles import match
from rsi_platform.protocols.model import ActivationRejected, Binding


class NativePromptMatchingTest(unittest.TestCase):
    def binding(self, family, version, protocol, slot):
        release = resolve(family, version)
        return Binding("invoice", "v1", f"invoice.{family}", family, version, protocol,
                       release.binding_revision(protocol), slot)

    def test_named_agent_projection_uses_version_specific_key(self):
        for version, key, field in (("1.18.32", "agent", "prompt"), ("2.4.0", "agents", "system"),
                                    ("2.4.6", "agents", "system")):
            with self.subTest(version=version):
                binding = self.binding("opencode", version, AGENT_PROMPT_PROTOCOL, "project/agents/invoice/opencode.json")
                base = {key: {"invoice": {"mode": "primary", "description": "Keep this", field: "Original"}}}
                adapter = NativePrompt(binding, "0" * 64, json.dumps(base))
                candidate = adapter.candidate("New instruction")
                native = json.loads(candidate.native["content"])
                self.assertEqual(native[key]["invoice"], {**base[key]["invoice"], field: "New instruction"})
                if version == "1.18.32":
                    self.assertEqual(native["$schema"], "https://opencode.ai/config.json")
                self.assertEqual(adapter.text(candidate), "New instruction")
                native[key]["invoice"]["mode"] = "subagent"
                with self.assertRaises(ActivationRejected):
                    adapter.text(replace(candidate, native={**candidate.native, "content": json.dumps(native)}))
                with self.assertRaises(ValueError):
                    NativePrompt(binding, "0" * 64, json.dumps({"foreign": base[key]}))

    def test_explicit_agent_schema_is_frozen(self):
        binding = self.binding("opencode", "1.18.32", AGENT_PROMPT_PROTOCOL, "project/agents/invoice/opencode.json")
        base = {"$schema": "https://example.invalid/schema", "agent": {"invoice": {"prompt": "Original"}}}
        adapter = NativePrompt(binding, "0" * 64, json.dumps(base))
        candidate = adapter.candidate("New instruction")
        self.assertEqual(json.loads(candidate.native["content"])["$schema"], base["$schema"])
        changed = candidate.native["content"].replace(base["$schema"], "https://example.invalid/other")
        with self.assertRaises(ActivationRejected):
            adapter.text(replace(candidate, native={**candidate.native, "content": changed}))

    def test_persona_keeps_remaining_fields_of_effective_row(self):
        for version in ("0.2.2-rc.5", "0.2.3-alpha.3", "0.2.3-alpha.4"):
            with self.subTest(version=version):
                binding = self.binding("dsh", version, PERSONA_PROTOCOL, PERSONA_SLOT)
                adapter = NativePrompt(binding, "0" * 64, """- id: system-prompt
  config:
    personaPrefix: Original
    personaSuffix: Keep this
    includeHarnessIdentity: false
""")
                candidate = adapter.candidate("New Persona")
                self.assertEqual(locked_git_path(candidate), "dsh/cordis.patch.yml")
                self.assertEqual(json.loads(candidate.native["content"]), [{"id": "system-prompt",
                    "config": {"personaPrefix": "New Persona", "personaSuffix": "Keep this", "includeHarnessIdentity": False}}])
                mutated = candidate.native["content"].replace("Keep this", "Unexpected")
                with self.assertRaises(ActivationRejected):
                    adapter.text(replace(candidate, native={**candidate.native, "content": mutated}))

    def test_prompt_algorithms_are_separate_from_skill(self):
        binding = self.binding("opencode", "2.4.6", RULES_PROTOCOL, RULES_SLOT)
        adapter = NativePrompt(binding, "0" * 64, "Business rules")
        self.assertEqual(locked_git_path(adapter.candidate("Updated rules")), "opencode/project/AGENTS.md")
        for algorithm in ("opro", "gepa"):
            self.assertEqual(match(algorithm, adapter.component, {"mode": "fixture"}, {}).label, "prompt")
        with self.assertRaisesRegex(ValueError, "NO_COMPATIBLE_SLOT"):
            match("skilladam", adapter.component, {"mode": "fixture"}, {})

    def test_agent_evidence_requires_the_native_agent_and_invoice_model_request(self):
        binding = self.binding("opencode", "2.4.6", AGENT_PROMPT_PROTOCOL, "project/agents/invoice/opencode.json")
        adapter = NativePrompt(binding, "0" * 64, '{"agents":{"invoice":{"system":"Original"}}}')
        candidate = adapter.candidate("New instruction")
        business = LockedBusiness(JsonHttp("http://127.0.0.1:1"), adapter, 1, 0.1)
        evidence = {"loader": "opencode.agents.system", "observed_agent": "invoice"}
        invoice = {"invoice_request": True, "system_text": "New instruction"}
        business._verify_prompt(candidate, "New instruction", evidence, [invoice])
        with self.assertRaises(ActivationRejected):
            business._verify_prompt(candidate, "New instruction", {**evidence, "observed_agent": "build"}, [invoice])
        with self.assertRaises(ActivationRejected):
            business._verify_prompt(candidate, "New instruction", evidence, [{**invoice, "invoice_request": False}])

    def test_unchanged_skill_keeps_its_prior_contract(self):
        release = resolve("opencode", "2.4.6")
        self.assertEqual(release.binding_revision(SKILL_PROTOCOL),
                         "88093da25429fea7e08b710ea06ad69997233306b40c15fae0153610f82bb7f9")
