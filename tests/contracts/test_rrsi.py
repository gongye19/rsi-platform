"""RRSI may edit multiple native resource kinds, within its frozen grants."""
import base64
import hashlib
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from rsi_platform.integrations.benchmarks.contracts import Case
from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOL, NativeBundle
from rsi_platform.integrations.harnesses.inventory import (
    compile_edit_plan,
    discover_resources,
    indexed_resources,
    resource_id,
)
from rsi_platform.integrations.harnesses.runtimes import catalog_revision
from rsi_platform.integrations.optimizers import guest_wire
from rsi_platform.integrations.optimizers.compatibility import automatic_edit_plan, require_runtime_pair
from rsi_platform.integrations.optimizers.host import SearchConfig
from rsi_platform.integrations.optimizers.manifests import OPTIMIZERS
from rsi_platform.integrations.optimizers.native_projection import NativeProjection
from rsi_platform.integrations.optimizers.plugins.rrsi.host import RrsiSearch
from rsi_platform.protocols.budget import TrialBudget
from rsi_platform.protocols.model import Binding

RRSI = OPTIMIZERS["rrsi"]

RULE = "project/AGENTS.md"
CONFIG = "project/opencode.json"
TOOL = "project/.opencode/tools/invoice.ts"
SKILL = "project/.opencode/skills/invoice/SKILL.md"
AGENT = "project/.opencode/agents/invoice.md"
HOOK = "project/.opencode/plugins/old.ts"


class RrsiContractTest(unittest.TestCase):
    def setUp(self):
        self.binding = Binding("invoice", "v1", "opencode", "opencode", "1.18.32", BUNDLE_PROTOCOL,
                               catalog_revision("opencode", "1.18.32"), "invoice")
        self.files = {RULE: "Rules", CONFIG: '{"agent":{"build":{"steps":4,"model":"fixed"}}}',
                      HOOK: "Legacy code"}

    def projection(self, plan):
        bundle = NativeBundle(self.binding, "a" * 64, self.files, plan, [item["id"] for item in plan])
        return NativeProjection(bundle, RRSI)

    def explicit_plan(self, *targets):
        return compile_edit_plan(self.binding, self.files, {"targets": list(targets)}, native_paths=True)

    def test_read_only_worktree_and_edits_preserve_original_line_endings(self):
        with patch.dict(sys.modules, {"guest_wire": guest_wire}), patch.object(sys, "path", sys.path.copy()):
            from rsi_platform.integrations.optimizers.plugins.rrsi.guest import bounded_workspace, platform_domain

        class Domain:
            def harness_dir(self, root):
                return root

        class Workspace:
            def _safe(self, name):
                return self.dir / name

        for text in ("first\nsecond\n", "first\r\nsecond\r\n", "first\r\nsecond\n"):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as directory:
                self.files[RULE] = text
                plan = self.explicit_plan({"id": resource_id("instructions_rules", RULE), "writable": False},
                                          {"id": resource_id("plugin_tool_system", HOOK)})
                projection = self.projection(plan)
                config = dict(train=["t"], targets=projection.targets, seed_candidate=projection.seed)
                domain = platform_domain(Domain, None, config, 1)
                root = Path(directory)
                for name, value in projection.seed.items():
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(value.encode())
                self.assertEqual(projection.materialize(domain.candidate(root)).id, projection.bundle.baseline_candidate().id)
                workspace = bounded_workspace(Workspace, projection.targets)()
                workspace.dir = root
                self.assertTrue(workspace.edit(RULE, "first", "changed").startswith("ERROR"))
                (root / HOOK).write_bytes(text.encode())
                self.assertTrue(workspace.edit(HOOK, "first", "changed").startswith("OK"))
                self.assertEqual(workspace.read(HOOK), text.replace("first", "changed"))

    def test_active_algorithms_and_automatic_edit_scope(self):
        self.assertTrue({"gepa", "rrsi"} <= OPTIMIZERS.keys())
        with self.assertRaisesRegex(ValueError, "AUTHOR_RUNTIME_PAIR_UNSUPPORTED"):
            require_runtime_pair(RRSI, "opencode", "0.0.0")
        self.files[TOOL] = "Existing tool"
        self.files["project/.opencode/tools/unindexed.ts"] = "Keep outside the search"
        indexed = indexed_resources("opencode", "1.18.32", self.files, [
            {"component": "instructions_rules", "path": RULE, "selector": []},
            {"component": "custom_tools", "path": TOOL, "selector": []},
            {"component": "plugin_tool_system", "path": HOOK, "selector": []},
            {"component": "execution_policy", "path": CONFIG, "selector": ["agent", "build", "steps"]},
        ])
        plan = automatic_edit_plan(self.binding, self.files, indexed, RRSI)
        projection = self.projection(plan)
        step = resource_id("execution_policy", CONFIG, ("agent", "build", "steps"))
        self.assertEqual(projection.seed, {RULE: "Rules", TOOL: "Existing tool", HOOK: "Legacy code",
                                           projection.slots[step]: "4"})
        with self.assertRaisesRegex(ValueError, "OPERATION_NOT_ALLOWED"):
            projection.materialize({name: value for name, value in projection.seed.items() if name != TOOL})

    def test_multicomponent_create_replace_delete_and_verify(self):
        step = resource_id("execution_policy", CONFIG, ("agent", "build", "steps"))
        plan = self.explicit_plan({"id": resource_id("instructions_rules", RULE)}, {"id": step, "choices": [4, 6]},
                                  {"path": AGENT, "component": "agent_definitions", "create": True},
                                  {"path": SKILL, "component": "skills", "create": True},
                                  {"path": TOOL, "component": "custom_tools", "create": True},
                                  {"id": resource_id("plugin_tool_system", HOOK), "delete": True})
        projected = self.projection(plan)
        candidate_values = {**projected.seed, RULE: "Use the invoice helper.", projected.slots[step]: "6",
                            TOOL: "export default {}", SKILL: "---\nname: invoice\ndescription: Check invoices\n---\nRead totals.",
                            AGENT: "---\nmode: subagent\ndescription: Verify invoices\n---\nFind adjustments."}
        candidate_values.pop(HOOK)
        candidate = projected.materialize(candidate_values)
        projected.bundle.verify(candidate)
        self.assertEqual(set(candidate.native["files"]), {RULE, CONFIG, AGENT, SKILL, TOOL})
        self.assertEqual(set(candidate.native["removed"]), {HOOK})
        self.assertEqual(json.loads(candidate.native["files"][CONFIG])["agent"]["build"], {"steps": 6, "model": "fixed"})
        with self.assertRaisesRegex(ValueError, "outside business choices"):
            projected.materialize({**candidate_values, projected.slots[step]: "100"})
        with self.assertRaisesRegex(ValueError, "outside the approved projection"):
            projected.materialize({**candidate_values, "project/unapproved.ts": "unapproved"})
        with self.assertRaisesRegex(ValueError, "Agent edits must preserve"):
            projected.materialize({**candidate_values, AGENT: candidate_values[AGENT].replace("mode: subagent", "mode: primary")})

    def test_skill_requires_a_matching_name_and_nonempty_description(self):
        projection = self.projection(self.explicit_plan({"path": SKILL, "component": "skills", "create": True}))
        for name, description in (("different", "Check invoices"), ("invoice", "''")):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "Invalid Skill"):
                projection.materialize({SKILL: f"---\nname: {name}\ndescription: {description}\n---\nBody"})

    def test_native_steps_enforce_the_runtime_type_with_optional_choices(self):
        step = resource_id("execution_policy", CONFIG, ("agent", "build", "steps"))
        projection = self.projection(self.explicit_plan({"id": step}))
        name = projection.slots[step]
        candidate = projection.materialize({name: "5"})
        self.assertEqual(json.loads(candidate.native["files"][CONFIG])["agent"]["build"]["steps"], 5)
        with self.assertRaisesRegex(ValueError, "must be a positive integer"):
            projection.materialize({name: "0"})
        with self.assertRaisesRegex(ValueError, "choices must be positive integers"):
            self.projection(self.explicit_plan({"id": step, "choices": [0, 4]}))

    def test_existing_whole_agent_keeps_its_mode(self):
        self.files[AGENT] = "---\nmode: primary\n---\nOriginal."
        resources = indexed_resources("opencode", "1.18.32", self.files,
                                      [{"component": "agent_definitions", "path": AGENT, "selector": []}])
        plan = automatic_edit_plan(self.binding, self.files, resources, RRSI)
        projected = self.projection(plan)
        updated = projected.materialize({AGENT: self.files[AGENT].replace("Original.", "New prompt.")})
        self.assertIn("mode: primary", updated.native["files"][AGENT])
        with self.assertRaisesRegex(ValueError, "Agent edits must preserve"):
            projected.materialize({AGENT: self.files[AGENT].replace("mode: primary", "mode: subagent")})


class RrsiBrokerTest(unittest.IsolatedAsyncioTestCase):
    async def test_worker_can_check_candidates_but_cannot_run_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "test.tar.gz"
            archive.write_bytes(b"fixture")
            optimizer = replace(RRSI, archive_sha256=hashlib.sha256(b"fixture").hexdigest())
            version = "1.18.32"
            binding = Binding("invoice", "v1", "opencode", "opencode", version, BUNDLE_PROTOCOL,
                              catalog_revision("opencode", version), "invoice")
            files = {RULE: "Rules"}
            plan = automatic_edit_plan(binding, files, discover_resources("opencode", version, files), optimizer)
            bundle = NativeBundle(binding, "a" * 64, files, plan, [entry["id"] for entry in plan])
            train, val = (Case(name, name, {"question": name}, "result") for name in ("train", "val"))

            class Reflection:
                calls = 0

            async def launch(_optimizer, _source, start, handle, **_kwargs):
                self.assertEqual(start["train"], [train.id])
                self.assertNotIn("val", start)
                self.assertIsNone(await handle({"operation": "check_candidate", "candidate": files}))
                error = await handle({"operation": "check_candidate", "candidate": {**files, "outside": "bad"}})
                self.assertIn("outside the approved projection", error)
                message = {"operation": "evaluate", "candidate": files, "case_ids": [val.id], "capture_traces": True}
                with self.assertRaisesRegex(ValueError, "only evaluate train cases"):
                    await handle(message)
                await handle({**message, "case_ids": [train.id]})
                for artifact_id in start["artifact_exports"]:
                    await handle({"operation": "artifact", "id": artifact_id,
                                  "content_b64": base64.b64encode(b"{}\n").decode()})
                return files

            async def evaluate(_candidate, cases, *, capture_traces):
                self.assertEqual(cases, [train])
                self.assertTrue(capture_traces)
                return [{"case_id": train.id, "score": 1, "total_tokens": 32}]

            settings = SearchConfig(optimizer=optimizer, native_bundle=bundle,
                                    parameters={"source_archive": str(archive), "sandbox_image": "sha256:" + "a" * 64},
                                    reflection_model={}, max_trials=10, max_proposals=5,
                                    benchmark_method="text_exact", trace_events=())
            for limit in (7, 8):
                host = RrsiSearch(replace(settings, max_trials=limit), Reflection(), launch)
                self.assertEqual(host.trial_budget(host.plan([train, val], 1), 1),
                                 TrialBudget(search=5, retries=limit - 7, acceptance=2))
            host = RrsiSearch(settings, Reflection(), launch)
            plan = host.plan([train, val], 1)
            result = await host.evolve(root / "output", [train, val], evaluate, lambda _: None,
                                       start=host.startup(plan), search_limit=host.trial_budget(plan, 1).search)
            self.assertEqual(result, bundle.baseline_candidate())
