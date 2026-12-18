"""Regression tests for the shared catalog and the write boundaries of optimizer candidates."""

import io
import json
import runpy
import sys
import tempfile
import unittest
from dataclasses import replace
from importlib.resources import files
from pathlib import Path
from unittest.mock import patch

from rsi_platform.application.commands.catalog import catalog
from rsi_platform.infrastructure.optimizer.sandbox import reply_lines
from rsi_platform.integrations.benchmarks.contracts import Case, Grade
from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOL, NativeBundle
from rsi_platform.integrations.harnesses.capabilities import GROUPS, group_catalog
from rsi_platform.integrations.harnesses.inventory import compile_edit_plan, discover_resources, resource_id
from rsi_platform.integrations.harnesses.runtimes import catalog_revision, specs_for
from rsi_platform.integrations.harnesses.runtimes.releases import (
    ACTIVE_RELEASES,
    catalog_records,
    resolve,
)
from rsi_platform.integrations.optimizers import guest_wire
from rsi_platform.integrations.optimizers.compatibility import (
    automatic_edit_plan,
    catalog_targets,
    require_runtime_pair,
)
from rsi_platform.integrations.optimizers.host import EvidenceAnalysis, SearchHost
from rsi_platform.integrations.optimizers.manifests import (
    OPTIMIZERS,
    RuntimeRule,
    optimizer_versions,
    resolve_optimizer,
)
from rsi_platform.integrations.optimizers.text_projection import TextProjection
from rsi_platform.protocols.model import Binding, BusinessResult

GEPA = OPTIMIZERS["gepa"]
RRSI = OPTIMIZERS["rrsi"]


# No registered optimizer may create a rules file on the supported runtimes, so the creation path is
# exercised with an optimizer that carries one extra verified rule.
CREATES_RULES = replace(GEPA, runtime_rules=(*GEPA.runtime_rules, RuntimeRule(
    "opencode", ("1.18.32",), "instructions_rules", "project/AGENTS.md", "create_text_file", "verified", "test fixture")))


class OptimizerContractTest(unittest.TestCase):
    def test_guest_imported_under_sdk_redirection_keeps_the_host_pipe(self):
        host, log = io.StringIO(), io.StringIO()
        with patch.object(sys, "__stdout__", host), patch.object(sys, "stdout", log):
            wire = runpy.run_path(guest_wire.__file__)
            wire["notify"]("evaluate", case_ids=["first"])
        self.assertEqual(json.loads(host.getvalue()), {"operation": "evaluate", "case_ids": ["first"]})
        self.assertEqual(log.getvalue(), "")

    def test_oversize_feedback_batch_preserves_rows_and_next_reply(self):
        rows = [{"score": 1, "output": str(i) * 50} for i in range(4)]
        with patch("rsi_platform.infrastructure.optimizer.sandbox._MAX_LINE", 150):
            lines = list(reply_lines("evaluate", rows)) + list(reply_lines("reflect", "ok"))
        self.assertTrue(all(len(line) < 150 for line in lines))
        with patch.object(sys, "stdin", io.StringIO(b"\n".join(lines).decode())), patch.object(guest_wire, "notify"):
            self.assertEqual(guest_wire.request("evaluate"), rows)
            self.assertEqual(guest_wire.request("reflect"), "ok")

    def test_registered_optimizers_have_a_host_strategy_and_guest_entrypoint(self):
        for name in OPTIMIZERS:
            for optimizer in optimizer_versions(name):
                with self.subTest(optimizer=optimizer.id, commit=optimizer.commit):
                    package = optimizer.package
                    expected = SearchHost if optimizer.benchmark_adapter else EvidenceAnalysis
                    self.assertTrue(issubclass(optimizer.host_strategy(), expected))
                    guest = optimizer.guest_files()
                    self.assertEqual(set(guest), {optimizer.entrypoint, "guest_wire.py"})
                    self.assertEqual(guest[optimizer.entrypoint].read_bytes(), files(package).joinpath("guest.py").read_bytes())
                    self.assertTrue(guest["guest_wire.py"].is_file())

    def test_exact_optimizer_version_declares_its_benchmark_inputs(self):
        train = Case("train-1", "train", {"question": "training"}, "train-key")
        val = Case("val-1", "val", {"question": "validation"}, "val-key")
        for optimizer in (GEPA, RRSI):
            with self.subTest(optimizer=optimizer.id):
                registered = resolve_optimizer(optimizer.name, optimizer.commit)
                adapter = registered.benchmark_adapter
                self.assertEqual(registered.identity["benchmark_adapter"], adapter.identity)
                self.assertEqual(adapter.startup((train, val), "text_exact"), {"train": [train.id], "val": [val.id]})
                with self.assertRaisesRegex(ValueError, "outside"):
                    adapter.startup((train, val, Case("hidden", "holdout", {}, None)), "text_exact")
                with self.assertRaisesRegex(ValueError, "requires nonempty train and val"):
                    adapter.startup((train,), "text_exact")

    def test_gepa_validation_feedback_contains_only_id_and_score_as_values(self):
        case = Case("val-1", "val", {"question": "private-to-evaluation"}, "reference")
        result = BusinessResult("answer", {}, {}, {"trace": {"events": [{"type": "hidden-trace"}]}})
        row = GEPA.benchmark_adapter.feedback(case, result, Grade(0.5, "private feedback"), "digest",
                                              capture_traces=True, trace_events=(), grading_method="json_fields")
        self.assertEqual(row, {"case_id": "val-1", "score": 0.5, "input": {}, "output": "", "reason": "", "trace": ()})

    def test_token_feedback_limits_apply_after_validation_redaction(self):
        adapter = RRSI.require_benchmark_adapter()
        result = BusinessResult("private output", {}, {"total_tokens": 45}, {})
        for split in ("train", "val"):
            case = Case("sample", split, {"question": "长" * 8_000}, "private reference")
            row = adapter.feedback(case, result, Grade(0, "x" * 5_000), "digest", capture_traces=False,
                                   trace_events=(), grading_method="json_fields", target_token_usage=True, failed=True)
            self.assertEqual(row["total_tokens"], 45)
            self.assertTrue(row["failed"])
            if split == "train":
                self.assertLessEqual(len(row["input"]["truncated"].encode()), 16_000)
                self.assertEqual(len(row["reason"]), 4_000)
            else:
                self.assertEqual((row["input"], row["output"], row["reason"]), ({}, "", ""))
                self.assertNotIn("trace_digest", row)

    def test_runtime_edit_code_is_pinned_for_native_edits_and_new_skill_headers(self):
        body_only = replace(GEPA, runtime_rules=tuple(rule for rule in GEPA.runtime_rules
                                                      if rule.operation != "create_text_file"))
        body_digest = body_only.registration["implementation_digest"]
        digests = {opt.name: opt.registration["implementation_digest"] for opt in (RRSI, GEPA)}
        with patch("rsi_platform.integrations.optimizers.manifests.native_edit_source", return_value=Path(__file__)):
            self.assertNotEqual(RRSI.registration["implementation_digest"], digests["rrsi"])
            self.assertNotEqual(GEPA.registration["implementation_digest"], digests["gepa"])
            self.assertEqual(body_only.registration["implementation_digest"], body_digest)

    def test_opencode_patch_releases_share_selectors_with_distinct_runtime_locks(self):
        versions = ("1.18.31", "1.18.32")
        self.assertEqual({row["version"] for row in catalog_records()
                          if row["maintenance"] == "active"}, {"1.18.31", "1.18.32", "2.5.1"})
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
        skill = "skills/example/SKILL.md"
        rule = "project/AGENTS.md"
        header = "---\nname: example\ndescription: Compute a payable invoice.\n---\n"
        bundle = self.bundle({skill: header + "Gross."}, [
            {"id": resource_id("skills", skill)},
            {"component": "instructions_rules", "path": rule, "create": True},
        ])
        projection = TextProjection(bundle, CREATES_RULES)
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
        updated = projection.materialize({**projection.seed, resource_ids[2]: "Updated"})
        self.assertEqual(updated.native["files"], {**files, "skills/invoice/SKILL.md":
                                                   files["skills/invoice/SKILL.md"].removesuffix("Body") + "Updated"})

    def test_automatic_creation_uses_only_a_verified_concrete_path(self):
        files = {"project/opencode.json": '{"agent":{"audit":{"prompt":"Audit"}}}'}
        rule = resource_id("instructions_rules", "project/AGENTS.md")
        self.assertNotIn(rule, self.automatic_projection(files, GEPA).seed)
        projection = self.automatic_projection(files, CREATES_RULES)
        self.assertEqual(projection.seed[rule], "")
        self.assertEqual(projection.materialize(projection.seed).native["files"], files)
        created = projection.materialize({**projection.seed, rule: "Rules"}).native["files"]
        self.assertEqual(created, {**files, "project/AGENTS.md": "Rules"})

    def test_catalog_distinguishes_verified_resources_and_version_selectors(self):
        def targets(family, version):
            return catalog_targets(specs_for(family, version), GEPA, family=family, version=version)

        active = targets("opencode", "1.18.31")
        self.assertEqual([(row["component"], row["location"], row["selector"], row["operation"]) for row in active], [
            ("instructions_rules", "project/AGENTS.md", [], "replace_text"),
            ("system_prompt", "project/opencode.json", ["agent", "<id>", "prompt"], "replace_text"),
            ("skills", "skills/<id>/SKILL.md", [], "replace_skill_body"),
            ("skills", "skills/<id>/SKILL.md", [], "create_text_file"),
            ("skills", "project/.opencode/skills", [], "replace_skill_body"),
            ("skills", "project/.opencode/skills", [], "create_text_file"),
        ])
        self.assertEqual(active, targets("opencode", "1.18.32"))
        self.assertEqual({row["status"] for row in active}, {"verified"})
        require_runtime_pair(GEPA, "opencode", "1.18.31")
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
        projection = TextProjection(self.bundle({path: "Baseline"}, [{"id": target}], "opencode", "1.18.31"), optimizer)
        self.assertEqual(projection.matches[target]["status"], "verified")

    def test_optimizer_revision_and_edit_operation_are_explicit(self):
        self.assertIs(resolve_optimizer("gepa", GEPA.commit), GEPA)
        with self.assertRaisesRegex(ValueError, "AUTHOR_OPTIMIZER_NOT_INTEGRATED"):
            resolve_optimizer("gepa", "0" * 40)
        path = "project/AGENTS.md"
        bundle = self.bundle({"project/opencode.json": "{}"},
                             [{"component": "instructions_rules", "path": path, "create": True}])
        self.assertEqual(TextProjection(bundle, CREATES_RULES).matches[resource_id("instructions_rules", path)]["operation"],
                         "create_text_file")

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
        for baseline_files, target in cases:
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "AUTHOR_TARGET_UNSUPPORTED"):
                TextProjection(self.bundle(baseline_files, [target], "opencode", "1.18.31"), GEPA)

    def test_guards_config_only_and_unregistered_algorithms(self):
        path = "project/opencode.json"
        bundle = self.bundle({path: json.dumps({"subagent_depth": 2})},
                             [{"id": resource_id("execution_policy", path, ("subagent_depth",))}])
        with self.assertRaisesRegex(ValueError, "AUTHOR_TARGET_UNSUPPORTED"):
            TextProjection(bundle, GEPA)
        with self.assertRaisesRegex(ValueError, "AUTHOR_OPTIMIZER_NOT_INTEGRATED"):
            resolve_optimizer("opro")
        with tempfile.TemporaryDirectory() as directory:
            wrong = Path(directory) / "author.tar.gz"
            wrong.write_bytes(b"not the pinned archive")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                GEPA.verify_source(wrong)

    def bundle(self, files, targets, family="opencode", version="1.18.32"):
        revision = catalog_revision(family, version)
        binding = Binding("invoice", "1", "runtime", family, version, BUNDLE_PROTOCOL, revision, "harness")
        grants = compile_edit_plan(binding, files, {"targets": targets}, native_paths=False)
        return NativeBundle(binding, "1" * 64, files, grants, [grant["id"] for grant in grants])

    def automatic_projection(self, files, optimizer, family="opencode", version="1.18.32", *, target=None):
        binding = Binding("invoice", "1", "runtime", family, version, BUNDLE_PROTOCOL,
                          catalog_revision(family, version), "harness")
        resources = discover_resources(family, version, files)
        grants = automatic_edit_plan(binding, files, resources, optimizer, target=target)
        bundle = NativeBundle(binding, "1" * 64, files, grants, [grant["id"] for grant in grants])
        return TextProjection(bundle, optimizer)
