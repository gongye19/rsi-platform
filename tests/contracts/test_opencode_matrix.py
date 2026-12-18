"""Keep the current OpenCode, optimizer, Trace and research package matrix aligned."""
import json
import tempfile
import unittest
from pathlib import Path

from rsi_platform.application.commands.catalog import catalog
from rsi_platform.application.setup.registrations import read_experiment
from rsi_platform.integrations.benchmarks.contracts import Case, Grade
from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOL, NativeBundle
from rsi_platform.integrations.harnesses.inventory import indexed_resources, resource_id
from rsi_platform.integrations.harnesses.runtimes import catalog_revision
from rsi_platform.integrations.optimizers.compatibility import automatic_edit_plan
from rsi_platform.integrations.optimizers.manifests import OPTIMIZERS
from rsi_platform.integrations.optimizers.host import optimizer_projection
from rsi_platform.protocols.model import Binding, BusinessResult
from rsi_platform.protocols.trace import CANONICAL_TRACE_FORMAT

GEPA = OPTIMIZERS["gepa"]
RRSI = OPTIMIZERS["rrsi"]

PROJECT = Path(__file__).resolve().parents[2]
VERSIONS = ("1.18.31", "1.18.32", "2.5.1")
FDA = "fdabench-report@lite-rs-train40-val20-s42"
NMC = "nmc-claims-retrieval@train35-val15-json2-339f1b02e2c5"


class OpenCodeMatrixTest(unittest.TestCase):
    def test_catalog_admits_exactly_six_current_combinations(self):
        active = [row for row in catalog() if row["maintenance"] == "active"]
        self.assertEqual([(row["family"], row["version"]) for row in active], [("opencode", v) for v in VERSIONS])
        for row in active:
            optimizers = row["bundle"]["author_optimizers"]
            self.assertEqual(set(optimizers), {"gepa", "rrsi"})
            for optimizer in optimizers.values():
                self.assertEqual(optimizer["registration"]["trace"]["formats"], (CANONICAL_TRACE_FORMAT,))
                self.assertTrue(optimizer["target_compatibility"])
                self.assertIn("skills", {target["component"] for target in optimizer["target_compatibility"]})

    def test_both_algorithms_materialize_the_five_nmc_targets_for_each_version(self):
        for version in VERSIONS:
            group, field = ("agents", "system") if version == "2.5.1" else ("agent", "prompt")
            path = "project/opencode.json"
            selector = [group, "nmc-verifier", field]
            files = {"project/AGENTS.md": "Verify the claim.", path: json.dumps({group: {"nmc-verifier": {field: "Base"}}})}
            index = [{"component": "instructions_rules", "path": "project/AGENTS.md", "selector": []},
                     {"component": "system_prompt", "path": path, "selector": selector}]
            for name in ("nmc-evidence", "nmc-search", "nmc-verdict"):
                skill = f"skills/{name}/SKILL.md"
                files[skill] = f"---\nname: {name}\ndescription: Verify a claim\n---\nBase"
                index.append({"component": "skills", "path": skill, "selector": []})
            resources = indexed_resources("opencode", version, files, index)
            binding = Binding("nmc-research", "demo", "nmc.opencode", "opencode", version, BUNDLE_PROTOCOL,
                              catalog_revision("opencode", version), "verification")
            target = resource_id("system_prompt", path, selector)
            for optimizer in (GEPA, RRSI):
                with self.subTest(version=version, optimizer=optimizer.name):
                    plan = automatic_edit_plan(binding, files, resources, optimizer)
                    self.assertEqual({row["id"] for row in plan}, set(resources))
                    bundle = NativeBundle(binding, "a" * 64, files, plan, list(resources))
                    projection = optimizer_projection(bundle, optimizer)
                    slot = target if optimizer is GEPA else projection.slots[target]
                    candidate = projection.materialize({**projection.seed, slot: "Revise"})
                    bundle.verify(candidate)
                    definition = json.loads(candidate.native["files"][path])[group]["nmc-verifier"]
                    self.assertEqual(definition[field], "Revise")

    def test_research_business_selects_its_pinned_benchmark_and_grader(self):
        platform = PROJECT / "examples/research.platform.example.toml"
        experiment = Path(self.enterContext(tempfile.TemporaryDirectory())) / "experiment.toml"
        for business, ref in (("fda", FDA), ("nmc", NMC)):
            experiment.write_text(f'schema = "rsi.experiment.v1"\noptimizer = "gepa"\nbusiness = "{business}"\n')
            spec = read_experiment(experiment, platform_config=platform)
            self.assertEqual(spec.registrations["benchmark"]["ref"], ref)
            self.assertRegex(spec.benchmark["package_digest"], r"^[0-9a-f]{64}$")
            if business == "fda":
                self.assertEqual(spec.benchmark["grader"]["url"], "https://fda-grader.example.invalid")
                self.assertEqual(spec.git["harness_id"], "fdabench")
            else:
                self.assertEqual(spec.business["revision"], "nmc.v3")
                self.assertNotIn("grader", spec.benchmark)

    def test_trace_summary_reaches_both_algorithms(self):
        source = {"trace": {"format": CANONICAL_TRACE_FORMAT, "spans": [{"span_id": "runtime", "name": "opencode"}],
                            "events": [{"seq": 1, "span_id": "runtime", "type": "model.summary",
                                        "data": {"tool_calls": 2}}]}}
        result = BusinessResult("report", {}, {"total_tokens": 100}, source)
        train, val = (Case(key, key, {"question": key}, "private reference") for key in ("train", "val"))
        for optimizer in (GEPA, RRSI):
            for method in ("http", "json_fields"):
                adapter = optimizer.benchmark_adapter
                payload = adapter.startup((train, val), method)
                self.assertEqual(payload, {"train": [train.id], "val": [val.id]})
                row = adapter.feedback(train, result, Grade(0.75, "grader evidence"), "digest",
                                       capture_traces=True, trace_events=optimizer.trace_events, grading_method=method)
                self.assertEqual(row["trace"][0]["event_type"], "model.summary")

    def test_rrsi_automatically_grants_a_v2_plugin_file_once(self):
        version = "2.5.1"
        path = "project/.opencode/plugin/experiment.ts"
        files = {path: "export const Experiment = async () => ({});"}
        binding = Binding("invoice-research", "demo", "invoice.opencode", "opencode", version, BUNDLE_PROTOCOL,
                          catalog_revision("opencode", version), "invoice")
        hook = {"component": "plugin_tool_system", "path": path, "selector": []}
        tool = {**hook, "component": "custom_tools"}
        shared = indexed_resources("opencode", version, files, [hook, tool])
        for component in ("plugin_tool_system", "custom_tools"):
            plan = automatic_edit_plan(binding, files, shared, RRSI, components=(component,))
            self.assertEqual([row["component"] for row in plan], [component])
        both = automatic_edit_plan(binding, files, shared, RRSI, components=("custom_tools", "plugin_tool_system"))
        self.assertEqual(len(both), 1)
        for index, expected_role in (([hook, tool], "tool"), ([hook], "hook")):
            with self.subTest(index=index):
                resources = indexed_resources("opencode", version, files, index)
                plan = automatic_edit_plan(binding, files, resources, RRSI)
                self.assertEqual([(row["path"], row["label"]) for row in plan], [(path, expected_role)])
                bundle = NativeBundle(binding, "a" * 64, files, plan, [row["id"] for row in plan])
                projection = optimizer_projection(bundle, RRSI)
                candidate = projection.materialize({path: files[path] + "\n"})
                bundle.verify(candidate)
