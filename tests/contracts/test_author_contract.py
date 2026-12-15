"""Regression tests for shared catalog and author candidate write boundaries."""

import json
import tempfile
import unittest
from dataclasses import asdict, replace
from importlib import import_module
from importlib.resources import files
from pathlib import Path

from rsi_platform.infrastructure.optimizer.sandbox import verify_source
from rsi_platform.application.bootstrap.commands import catalog
from rsi_platform.integrations.optimizers.host import AuthorSearch
from rsi_platform.integrations.benchmarks.contracts import Case, Grade
from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOL, NativeBundle
from rsi_platform.integrations.harnesses.capabilities import GROUPS, group_catalog
from rsi_platform.integrations.harnesses.registry import (
    ACTIVE_RELEASES,
    catalog_records,
    resolve,
)
from rsi_platform.integrations.harnesses.inventory import compile_edit_plan, discover_resources, resource_id
from rsi_platform.integrations.harnesses.runtimes import catalog_revision, specs_for
from rsi_platform.integrations.optimizers.compatibility import automatic_edit_plan, catalog_targets, group_coverage, require_runtime_pair
from rsi_platform.integrations.optimizers.registry import (
    ACE,
    GEPA,
    OPTIMIZERS,
    SKILLADAM,
    SKILLOPT,
    RuntimeRule,
    optimizer_versions,
    resolve_author,
)
from rsi_platform.integrations.optimizers.text_projection import TextProjection
from rsi_platform.protocols.model import Binding, BusinessResult, digest


class AuthorContractTest(unittest.TestCase):
    def test_registered_authors_have_a_host_strategy_and_guest_entrypoint(self):
        for name in OPTIMIZERS:
            for optimizer in optimizer_versions(name):
                with self.subTest(optimizer=optimizer.id, commit=optimizer.commit):
                    package = optimizer.package
                    self.assertTrue(issubclass(import_module(f"{package}.host").STRATEGY, AuthorSearch))
                    self.assertTrue(files(package).joinpath("guest.py").is_file())

    def test_exact_optimizer_version_declares_its_benchmark_inputs(self):
        train = Case("train-1", "train", {"question": "training"}, "train-key")
        val = Case("val-1", "val", {"question": "validation"}, "val-key")
        for optimizer in (GEPA, SKILLOPT, SKILLADAM, ACE):
            registered = resolve_author(optimizer.name, optimizer.commit)
            adapter = registered.benchmark_adapter
            with self.subTest(optimizer=optimizer.id):
                self.assertEqual(registered.identity["benchmark_adapter"], adapter.identity)
                payload = adapter.startup((train, val), "text_exact")
                self.assertEqual((payload["train"], payload["val"]), ([train.id], [val.id]))
                if optimizer is GEPA:
                    self.assertEqual(set(payload), {"train", "val"})
                else:
                    self.assertEqual(payload["case_inputs"][val.id], val.public)
                if optimizer is ACE:
                    self.assertEqual(payload["train_references"], {train.id: train.expected})
                else:
                    self.assertNotIn("train_references", payload)
                with self.assertRaisesRegex(ValueError, "requires nonempty train and val"):
                    adapter.startup((train,), "text_exact")
        with self.assertRaisesRegex(ValueError, "does not support json_fields"):
            ACE.benchmark_adapter.startup((train, val), "json_fields")

    def test_gepa_validation_feedback_contains_only_id_and_score_as_values(self):
        case = Case("val-1", "val", {"question": "private-to-evaluation"}, "reference")
        result = BusinessResult("answer", {}, {}, {"trace": {"events": [{"type": "hidden-trace"}]}})
        row = GEPA.benchmark_adapter.feedback(case, result, Grade(0.5, "private feedback"), "digest",
                                              capture_traces=True, trace_events=(), grading_method="json_fields")
        self.assertEqual(row, {"case_id": "val-1", "score": 0.5, "input": {}, "output": "", "reason": "", "trace": ()})

    def test_opencode_patch_releases_share_selectors_with_distinct_runtime_locks(self):
        versions = ("1.18.31", "1.18.32", "1.18.33")
        self.assertEqual({row["version"] for row in catalog_records()
                          if row["family"] == "opencode" and row["maintenance"] == "active"}, set(versions))
        self.assertEqual(len({resolve("opencode", version).source_commit for version in versions}), len(versions))
        self.assertEqual(len({specs_for("opencode", version) for version in versions}), 1)
        with self.assertRaisesRegex(ValueError, "RUNTIME_VERSION_UNSUPPORTED"):
            specs_for("opencode", "1.18.30")

    def test_active_catalogs_have_seven_groups(self):
        for family, version in sorted(ACTIVE_RELEASES):
            with self.subTest(family=family):
                specs = specs_for(family, version)
                groups = group_catalog(spec.component for spec in specs)
                self.assertEqual(set(groups), set(GROUPS))
                self.assertTrue(all(group["components"] for group in groups.values()))

    def test_named_text_can_create_missing_rules_without_mutating_skill_header(self):
        skill = "project/.claude/skills/example/SKILL.md"
        rule = "project/CLAUDE.md"
        header = "---\nname: example\ndescription: Compute a payable invoice.\n---\n"
        bundle = self.bundle({skill: header + "Gross."}, [
            {"id": resource_id("skills", skill)},
            {"component": "instructions_rules", "path": rule, "create": True},
        ])
        projection = TextProjection(bundle, GEPA)
        self.assertEqual(projection.materialize(projection.seed), bundle.baseline_candidate())
        new = projection.materialize({resource_id("skills", skill): "Net.", resource_id("instructions_rules", rule): "Rules."})
        self.assertEqual(new.native["files"], {skill: header + "Net.", rule: "Rules."})
        with self.assertRaisesRegex(ValueError, "unexpected component set"):
            projection.materialize({**projection.seed, "project/outside": "change"})

    def test_gepa_automatically_seeds_all_supported_resources_for_the_runtime_version(self):
        files = {"project/AGENTS.md": "Rules", "project/opencode.json": '{"agent":{"audit":{"prompt":"Audit"}}}',
                 **{f"skills/{name}/SKILL.md": f"---\nname: {name}\ndescription: Skill\n---\nBody"
                    for name in ("invoice", "report")}}
        resource_ids = (
            resource_id("instructions_rules", "project/AGENTS.md"),
            resource_id("system_prompt", "project/opencode.json", ("agent", "audit", "prompt")),
            resource_id("skills", "skills/invoice/SKILL.md"),
            resource_id("skills", "skills/report/SKILL.md"),
        )
        projection = self.automatic_projection(files, GEPA)
        self.assertEqual(set(projection.seed), set(resource_ids))
        self.assertEqual(self.automatic_projection(files, GEPA, version="1.18.33").seed,
                         {resource_ids[0]: "Rules"})
        updated = projection.materialize({**projection.seed, resource_ids[2]: "Updated"})
        self.assertEqual(updated.native["files"], {**files, "skills/invoice/SKILL.md":
                                                   files["skills/invoice/SKILL.md"].removesuffix("Body") + "Updated"})

    def test_single_target_optimizer_requires_a_choice_only_among_multiple_supported_resources(self):
        files = {f"skills/{name}/SKILL.md": f"---\nname: {name}\ndescription: Skill\n---\nBody"
                 for name in ("invoice", "report")}
        path, body = next(iter(files.items()))
        target = resource_id("skills", path)
        for optimizer in (SKILLOPT, SKILLADAM):
            with self.subTest(optimizer=optimizer.id):
                self.assertEqual(self.automatic_projection({path: body}, optimizer).seed, {target: "Body"})
                with self.assertRaisesRegex(ValueError, 'Set target = "<resource-id>"'):
                    self.automatic_projection(files, optimizer)
                self.assertEqual(self.automatic_projection(files, optimizer, target=target).seed, {target: "Body"})
                with self.assertRaisesRegex(ValueError, "AUTHOR_TARGET_UNSUPPORTED"):
                    self.automatic_projection(files, optimizer, target="outside")

    def test_automatic_creation_uses_only_a_verified_concrete_path(self):
        files = {"project/.claude/rsi-system-prompt.md": "Prompt"}
        projection = self.automatic_projection(files, GEPA, "claude-code", "2.1.334")
        rule = resource_id("instructions_rules", "project/CLAUDE.md")
        self.assertEqual(projection.seed[rule], "")
        self.assertEqual(projection.materialize(projection.seed).native["files"], files)
        created = projection.materialize({**projection.seed, rule: "Rules"}).native["files"]
        self.assertEqual(created, {**files, "project/CLAUDE.md": "Rules"})

    def test_original_skill_optimizers_share_native_body_and_reject_other_targets(self):
        skill = "project/.claude/skills/example/SKILL.md"
        rule = "project/CLAUDE.md"
        header = "---\nname: example\ndescription: Compute a payable invoice.\n---\n"
        files = {skill: header + "Gross.", rule: "## FORMULAS & CALCULATIONS\nStart with the invoice."}
        skill_id, rule_id = resource_id("skills", skill), resource_id("instructions_rules", rule)
        skill_bundle = self.bundle(files, [{"id": skill_id}])
        rules_bundle = self.bundle(files, [{"id": rule_id}])
        for optimizer in (SKILLOPT, SKILLADAM):
            with self.subTest(optimizer=optimizer.id):
                projection = TextProjection(skill_bundle, optimizer)
                candidate = projection.materialize({skill_id: "Net."})
                self.assertEqual(candidate.native["files"], {**files, skill: header + "Net."})
                with self.assertRaisesRegex(ValueError, "AUTHOR_TARGET_UNSUPPORTED"):
                    TextProjection(rules_bundle, optimizer)
        self.assertEqual(TextProjection(rules_bundle, ACE).seed, {rule_id: files[rule]})
        with self.assertRaisesRegex(ValueError, "AUTHOR_TARGET_UNSUPPORTED"):
            TextProjection(skill_bundle, ACE)
        for family, version in sorted(ACTIVE_RELEASES):
            specs = specs_for(family, version)
            groups = {"skills_references"} if (family, version) != ("opencode", "1.18.33") else set()
            self.assertEqual(set(group_coverage(catalog_targets(specs, SKILLOPT, family=family, version=version))), groups)
            self.assertNotIn("skills_references", group_coverage(catalog_targets(specs, ACE, family=family, version=version)))

    def test_catalog_distinguishes_verified_resources_and_version_selectors(self):
        def targets(family, version):
            return catalog_targets(specs_for(family, version), GEPA, family=family, version=version)

        active = targets("opencode", "1.18.31")
        self.assertEqual([(row["component"], row["location"], row["selector"], row["operation"]) for row in active], [
            ("instructions_rules", "project/AGENTS.md", [], "replace_text"),
            ("system_prompt", "project/opencode.json", ["agent", "<id>", "prompt"], "replace_text"),
            ("skills", "skills/<id>/SKILL.md", [], "replace_skill_body"),
        ])
        self.assertEqual(active, targets("opencode", "1.18.32"))
        self.assertEqual([row["component"] for row in targets("opencode", "1.18.33")], ["instructions_rules"])
        self.assertEqual(targets("opencode", "2.4.6"), [])
        self.assertEqual({row["status"] for row in active}, {"verified"})
        require_runtime_pair(GEPA, "opencode", "1.18.31")
        with self.assertRaisesRegex(ValueError, "AUTHOR_RUNTIME_PAIR_UNSUPPORTED"):
            require_runtime_pair(ACE, "opencode", "1.18.31")
        with self.assertRaisesRegex(ValueError, "AUTHOR_RUNTIME_PAIR_UNSUPPORTED"):
            require_runtime_pair(replace(GEPA, commit="1" * 40, runtime_rules=()), "opencode", "1.18.31")

    def test_source_inventory_has_22_audited_components_in_seven_groups(self):
        row = next(row for row in catalog() if (row["family"], row["version"]) == ("opencode", "1.18.31"))
        audited = row["source_inventory"]
        self.assertEqual(audited["commit"], row["source_commit"])
        self.assertEqual(audited["count"], 22)
        self.assertEqual({item["capability_group"] for item in audited["surface"]}, set(GROUPS))
        gepa = row["bundle"]["author_optimizers"]["gepa"]
        parents = {item["id"]: item["capability_group"] for item in audited["surface"]}
        self.assertTrue(all(parents[target["component"]] == target["capability_group"]
                            for target in gepa["target_compatibility"]))
        self.assertEqual(gepa["upstream_version"], "0.1.4")

    def test_version_rule_blocks_the_same_operation_seen_by_catalog_and_projection(self):
        path = "project/AGENTS.md"
        target = resource_id("instructions_rules", path)
        rule = RuntimeRule("opencode", ("1.18.32",), "instructions_rules", path,
                           "replace_text", "blocked", "fixture limitation")
        optimizer = replace(GEPA, runtime_rules=(*GEPA.runtime_rules, rule))
        targets = catalog_targets(specs_for("opencode", "1.18.32"), optimizer, family="opencode", version="1.18.32")
        self.assertEqual({row["operation"]: row["status"] for row in targets if row["location"] == path},
                         {"replace_text": "blocked"})
        with self.assertRaisesRegex(ValueError, "blocked.*fixture limitation"):
            TextProjection(self.bundle({path: "Baseline"}, [{"id": target}], "opencode", "1.18.32"), optimizer)
        projection = TextProjection(self.bundle({path: "Baseline"}, [{"id": target}], "opencode", "1.18.33"), optimizer)
        self.assertEqual(projection.matches[target]["status"], "verified")

    def test_optimizer_revision_and_edit_operation_are_explicit(self):
        self.assertIs(resolve_author("gepa", GEPA.commit), GEPA)
        with self.assertRaisesRegex(ValueError, "AUTHOR_OPTIMIZER_NOT_INTEGRATED"):
            resolve_author("gepa", "0" * 40)
        path = "project/CLAUDE.md"
        bundle = self.bundle({"project/.claude/rsi-system-prompt.md": "Keep stable"},
                             [{"component": "instructions_rules", "path": path, "create": True}])
        self.assertEqual(TextProjection(bundle, GEPA).matches[resource_id("instructions_rules", path)]["operation"],
                         "create_text_file")
        with self.assertRaisesRegex(ValueError, "AUTHOR_TARGET_UNSUPPORTED"):
            TextProjection(bundle, ACE)

    def test_opencode_31_rejects_unlisted_edit_operations_and_locations(self):
        rule = "project/AGENTS.md"
        metadata = "project/.opencode/tool-metadata.json"
        markdown_agent = "project/.opencode/agents/invoice-auditor.md"
        cases = (
            ({"project/opencode.json": "{}"}, {"component": "instructions_rules", "path": rule, "create": True}),
            ({metadata: '{"search":{"description":"Locate invoices"}}'},
             {"id": resource_id("tool_description", metadata, ("search", "description"))}),
            ({markdown_agent: "Audit invoices."}, {"id": resource_id("system_prompt", markdown_agent, ("body",))}),
        )
        for files, target in cases:
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "AUTHOR_TARGET_UNSUPPORTED"):
                TextProjection(self.bundle(files, [target], "opencode", "1.18.31"), GEPA)

    def test_guards_config_only_and_unregistered_algorithms(self):
        path = "project/.claude/settings.json"
        bundle = self.bundle({path: json.dumps({"autoMemoryEnabled": True})},
                             [{"id": resource_id("memory", path, ("autoMemoryEnabled",))}])
        with self.assertRaisesRegex(ValueError, "AUTHOR_TARGET_UNSUPPORTED"):
            TextProjection(bundle, GEPA)
        with self.assertRaisesRegex(ValueError, "AUTHOR_OPTIMIZER_NOT_INTEGRATED"):
            resolve_author("opro")
        with tempfile.TemporaryDirectory() as directory:
            wrong = Path(directory) / "author.tar.gz"
            wrong.write_bytes(b"not the pinned archive")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                verify_source(wrong, GEPA)

    def bundle(self, files, targets, family="claude-code", version="2.1.334"):
        revision = digest([asdict(spec) for spec in specs_for(family, version)])
        binding = Binding("invoice", "1", "claude", family, version, BUNDLE_PROTOCOL, revision, "harness")
        grants = compile_edit_plan(binding, files, {"targets": targets}, GEPA)
        return NativeBundle(binding, "1" * 64, files, grants, [grant["id"] for grant in grants], None, {})

    def automatic_projection(self, files, optimizer, family="opencode", version="1.18.32", *, target=None):
        binding = Binding("invoice", "1", "runtime", family, version, BUNDLE_PROTOCOL,
                          catalog_revision(family, version), "harness")
        resources = discover_resources(family, version, files)
        grants = automatic_edit_plan(binding, files, resources, optimizer, target=target)
        bundle = NativeBundle(binding, "1" * 64, files, grants, [grant["id"] for grant in grants], None, {})
        return TextProjection(bundle, optimizer)
