"""Check the selectable examples against the registered runtime and a local inventory."""
import json
import re
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from rsi_platform.application.commands.catalog import catalog
from rsi_platform.application.setup.baseline import discover
from rsi_platform.application.setup.config import _prepare_bundle
from rsi_platform.application.setup.registrations import read_experiment
from rsi_platform.integrations.harnesses.activation import restore_business_candidate, runtime_identity
from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOL
from rsi_platform.integrations.harnesses.documents import parse_document
from rsi_platform.integrations.harnesses.runtimes import catalog_revision
from rsi_platform.integrations.optimizers.host import optimizer_projection
from rsi_platform.integrations.optimizers.plugins.gepa.guest import reflection_example
from rsi_platform.integrations.optimizers.text_projection import TextProjection
from rsi_platform.protocols.model import Binding

CONFIGS = Path(__file__).resolve().parents[2] / "configs"
PLATFORM = CONFIGS / "platform.example.toml"
REFERENCE = CONFIGS.parent / "docs/internal/experiment.md"


def example_harness(version):
    group, prompt, tools = ("agents", "system", "plugins") if version == "2.5.1" else ("agent", "prompt", "tools")
    config = "project/opencode.json"
    rules = "project/AGENTS.md"
    agent = "project/.opencode/agents/build.md"
    skill = "skills/invoice/SKILL.md"
    tool = f"project/.opencode/{tools}/lookup.ts"
    plugin = "project/.opencode/plugins/audit.ts"
    files = {config: json.dumps({group: {"build": {prompt: "Do this.", "description": "Builder", "steps": 4}}}),
             rules: "Rules", agent: "---\nmode: primary\ndescription: Build\n---\nBody",
             skill: "---\nname: invoice\ndescription: Check\n---\nCheck invoices.", tool: "export {}", plugin: "export {}"}
    index = [
        {"component": "instructions_rules", "path": rules, "selector": []},
        {"component": "system_prompt", "path": config, "selector": [group, "build", prompt]},
        {"component": "system_prompt", "path": agent, "selector": ["body"]},
        {"component": "agent_definitions", "path": config, "selector": [group, "build", "description"]},
        {"component": "execution_policy", "path": config, "selector": [group, "build", "steps"]},
        {"component": "skills", "path": skill, "selector": []},
        {"component": "custom_tools", "path": tool, "selector": []},
        {"component": "plugin_tool_system", "path": plugin, "selector": []},
    ]
    binding = Binding("invoice-service", "invoice.v1", "test", "opencode", version, BUNDLE_PROTOCOL,
                      catalog_revision("opencode", version), "invoice")
    baseline = SimpleNamespace(files=files, manifest={"resources": index})
    return SimpleNamespace(binding=binding, artifact="a" * 64, evidence_stage="native",
                           source=SimpleNamespace(baseline=baseline, identity={}))


class ConfigExamplesTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "experiment.toml"

    def prepare(self, text, harness):
        self.path.write_text(text)
        self.platform = self.path.with_name("platform.toml")
        version = harness.binding.runtime_version
        self.platform.write_text(PLATFORM.read_text().replace("opencode@1.18.32", f"opencode@{version}"))
        self.spec = read_experiment(self.path, platform_config=self.platform)
        self.assertEqual(set(self.spec.runtime_assertions), {("opencode", version)})
        return _prepare_bundle(self.spec, harness, replaying=False, frozen_selection=None)

    def test_each_versioned_example_matches_the_active_catalog(self):
        for release in catalog():
            if release["maintenance"] != "active" or release["family"] != "opencode":
                continue
            version = release["version"]
            harness = example_harness(version)
            for name, registration in release["bundle"]["author_optimizers"].items():
                with self.subTest(version=version, optimizer=name):
                    ref = registration["registration"]["ref"]
                    folder = CONFIGS / "experiments" / name / ref.split("@")[1] / "opencode"
                    text = (folder / f"{version}.example.toml").read_text()
                    defaults = tomllib.loads(text)
                    self.assertEqual(defaults["optimizer"], ref)
                    self.assertEqual(defaults["expected_runtime"], f"opencode@{version}")
                    self.assertEqual(defaults["components"], ["system_prompt"])
                    self.assertEqual({g.component for g in self.prepare(text, harness).grants}, {"system_prompt"})
                    allowed = {row["component"] for row in registration["target_compatibility"]
                               if row["status"] == "verified" and row["operation"].startswith("replace_")}
                    # Enable the choices as written, so a missing component or comma fails the test.
                    prefix, choices = text.split("components = [", 1)
                    choices, suffix = choices.split("]", 1)
                    template = prefix + suffix
                    menu = prefix + "components = [" + choices.replace('# "', '"') + "]" + suffix
                    self.assertCountEqual(tomllib.loads(menu)["components"], allowed)
                    for component in sorted(allowed):
                        with self.subTest(component=component):
                            one = prefix + f'components = ["{component}"]' + suffix
                            self.assertEqual({g.component for g in self.prepare(one, harness).grants}, {component})
                    bundle = self.prepare(menu, harness)
                    self.assertEqual({grant.component for grant in bundle.grants}, allowed)
                    with patch("rsi_platform.application.setup.baseline.registered_harness", return_value=harness):
                        result = discover(self.path, platform_config=self.platform)
                    self.assertEqual(result["editable_components"], sorted(allowed))
                    ids = {row["id"] for rows in result["components"].values() for row in rows if row["editable"]}
                    self.assertEqual(ids, {g.id for g in bundle.grants})
                    existing = self.prepare(template.replace('# skills = "existing"', 'skills = "existing"'), harness)
                    self.assertEqual([g.path for g in existing.grants], ["skills/invoice/SKILL.md"])
                    for mode in ("new", "both"):
                        example = template.replace(f'# skills = "{mode}"', f'skills = "{mode}"')
                        bundle = self.prepare(example.replace("# skill_slots =", "skill_slots ="), harness)
                        self.assertEqual(len([g for g in bundle.grants if g.create]), 2)
                        old = [g.path for g in bundle.grants if not g.create]
                        self.assertEqual(old, [] if mode == "new" else ["skills/invoice/SKILL.md"])
                        self.assertTrue(all(g.label == "skill" and not g.delete for g in bundle.grants))
                        self.check_reserved_slots(bundle, harness, name)

    def check_reserved_slots(self, bundle, harness, optimizer):
        projection = optimizer_projection(bundle, self.spec.optimizer)
        self.assertEqual(projection.materialize(projection.seed), bundle.baseline_candidate())
        path = "skills/rsi-skill-2/SKILL.md"
        body = "Use for invoice totals.\nCheck the tax."
        if optimizer == "gepa":
            key = f"skills:{path}"
            value = body
            row = dict(input="invoice", output="total", score=0, reason="wrong", trace=[])
            feedback = reflection_example(row, key, {key: None})["Feedback"]
            self.assertIn("when to use", feedback["new_skill"])
        else:
            key = path
            value = "---\nname: rsi-skill-2\ndescription: Use for invoice totals.\n---\n" + body
        candidate = projection.materialize({**projection.seed, key: value})
        files = candidate.native["files"].copy()
        doc = parse_document(files.pop(path), "markdown")
        self.assertEqual(doc["frontmatter"], {"name": "rsi-skill-2", "description": "Use for invoice totals."})
        self.assertEqual(doc["body"], body)
        self.assertEqual(files, harness.source.baseline.files)
        bundle.verify(candidate)
        with self.assertRaises(ValueError):
            projection.materialize({**projection.seed, key.replace("-2/", "-3/"): value})
        if not any(not g.create for g in bundle.grants):
            with self.assertRaises(ValueError):
                projection.materialize({**projection.seed, key.replace("rsi-skill-2", "invoice"): value})

    def test_modes_reserve_only_free_paths_and_replay_the_frozen_selection(self):
        harness = example_harness("1.18.32")
        baseline = harness.source.baseline
        baseline.files["project/.opencode/skills/rsi-skill-1/SKILL.md"] = "Unindexed"
        baseline.files["skills/rsi-skill-2/notes.md"] = "Keep this directory"
        top = 'optimizer = "gepa"\n'
        new = self.prepare(top + 'skills = "new"', harness)
        self.assertEqual([g.path for g in new.grants], ["skills/rsi-skill-3/SKILL.md"])
        mixed = self.prepare(top + 'components = ["system_prompt"]\nskills = "both"\nskill_slots = 2', harness)
        self.assertEqual({g.component for g in mixed.grants if not g.create}, {"system_prompt", "skills"})
        self.assertEqual({g.path for g in mixed.grants if g.create},
                         {"skills/rsi-skill-3/SKILL.md", "skills/rsi-skill-4/SKILL.md"})
        replay = _prepare_bundle(self.spec, harness, replaying=True, frozen_selection=mixed.selection)
        self.assertEqual(replay.selection, mixed.selection)
        self.assertEqual(replay.baseline_candidate(), mixed.baseline_candidate())

    def test_both_can_start_without_existing_skills_and_still_checks_other_components(self):
        harness = example_harness("1.18.32")
        baseline = harness.source.baseline
        del baseline.files["skills/invoice/SKILL.md"]
        index = baseline.manifest["resources"]
        index[:] = [item for item in index if item["component"] != "skills"]
        for name in ("gepa", "rrsi"):
            with self.subTest(optimizer=name):
                top = f'optimizer = "{name}"\n'
                both = self.prepare(top + 'skills = "both"\nskill_slots = 2', harness)
                self.assertEqual(len(both.grants), 2)
                self.assertTrue(all(g.create and g.label == "skill" for g in both.grants))
                self.check_reserved_slots(both, harness, name)
                with self.assertRaisesRegex(ValueError, "Unavailable components.*skills"):
                    self.prepare(top + 'skills = "existing"', harness)
                with self.assertRaisesRegex(ValueError, "Unavailable components.*missing"):
                    self.prepare(top + 'skills = "both"\ncomponents = ["missing"]', harness)

    def test_invalid_skill_modes_never_expand_the_edit_scope(self):
        harness = example_harness("1.18.32")
        top = 'optimizer = "gepa"\n'
        for bad in ('', 'skills = []', 'skills = ["invoice"]', 'skills = "other"', 'skill_slots = 1',
                    'components = ["skills"]\nskills = "new"', 'skills = "new"\ntargets = []',
                    'skills = "existing"\nskill_slots = 1', 'skills = "new"\ncomponents = ["missing"]',
                    'new_skills = { audit = "Check" }',
                    *(f'skills = "both"\nskill_slots = {v}' for v in ("0", "-1", "true", "1.5", '"2"', "128", "129"))):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.prepare(top + bad, harness)

    def check_new_skill(self, bundle, harness):
        projection = TextProjection(bundle, self.spec.optimizer)
        self.assertEqual(projection.materialize(projection.seed), bundle.baseline_candidate())
        grant, = [g for g in bundle.grants if g.create]
        self.assertEqual(projection.seed[grant.id], "")
        empty = projection.materialize({**projection.seed, grant.id: "  "})
        self.assertEqual(empty, bundle.baseline_candidate())
        candidate = projection.materialize({**projection.seed, grant.id: "核验税额。"})
        files = candidate.native["files"].copy()
        document = parse_document(files.pop(grant.path), "markdown")
        self.assertEqual(files, harness.source.baseline.files)
        self.assertEqual(document["frontmatter"], {"name": "invoice-audit", "description": "核对发票税额"})
        self.assertEqual(document["body"], "核验税额。")
        identity = runtime_identity(harness.binding, harness.artifact)
        restored, _ = restore_business_candidate(candidate.record(), identity, files, harness.evidence_stage)
        self.assertEqual(candidate, restored)
        with self.assertRaisesRegex(ValueError, "unexpected component set"):
            projection.materialize({**projection.seed, "skills:skills/extra/SKILL.md": "unauthorized"})

    def test_gepa_can_select_one_of_two_skills_and_reserve_a_third(self):
        harness = example_harness("1.18.32")
        baseline = harness.source.baseline
        second = "skills/report/SKILL.md"
        baseline.files[second] = "---\nname: report\ndescription: Report\n---\nBody"
        baseline.manifest["resources"].append({"component": "skills", "path": second, "selector": []})
        header = 'schema = "rsi.experiment.v1"\noptimizer = "gepa@v1"\n'
        both = self.prepare(header + 'skills = "existing"', harness)
        self.assertEqual({g.path for g in both.grants}, {"skills/invoice/SKILL.md", second})
        existing = '[[targets]]\nid = "skills:skills/report/SKILL.md"\noperation = "replace_skill_body"\n'
        self.assertEqual([g.path for g in self.prepare(header + existing, harness).grants], [second])
        new = ('[[targets]]\ncomponent = "skills"\noperation = "create_text_file"\n'
               'path = "project/.opencode/skills/invoice-audit/SKILL.md"\ndescription = "核对发票税额"\n')
        mixed = self.prepare(header + existing + new, harness)
        self.assertEqual([g.path for g in mixed.grants if not g.create], [second])
        self.check_new_skill(mixed, harness)
        config = SimpleNamespace(native_bundle=mixed, optimizer=self.spec.optimizer, capture={},
                                 parameters=self.spec.parameters, max_trials=40, max_proposals=4, validation_repeats=1)
        with patch.object(type(self.spec.optimizer), "verify_source"):
            host = self.spec.optimizer.host_strategy()(config, None, None)
        with patch.object(host, "benchmark_inputs", return_value={"train": ["a"], "val": ["b"]}):
            plan = host.plan([], 1)
        key, = [g.id for g in mixed.grants if g.create]
        self.assertEqual(plan["new_skills"], {key: "核对发票税额"})
        self.assertEqual(plan["seed_candidate"][key], "")
        row = dict(input="invoice", output="total", score=0, reason="wrong", trace=[])
        feedback = reflection_example(row, key, plan["new_skills"])["Feedback"]
        self.assertIn("核对发票税额", feedback["new_skill"])
        self.assertNotIn("new_skill", reflection_example(row, f"skills:{second}", plan["new_skills"])["Feedback"])
        replay = _prepare_bundle(self.spec, harness, replaying=True, frozen_selection=mixed.selection)
        self.check_new_skill(replay, harness)
        for invalid in (new.replace("invoice-audit", "report"), new.replace("invoice-audit", "bad/path"),
                        new.replace("invoice-audit", "Bad_Name"), new.replace("核对发票税额", " "),
                        new.replace("project/.opencode/skills/invoice-audit", "skills/report"),
                        new + new.replace("project/.opencode/", ""), existing + 'description = "extra"'):
            with self.subTest(target=invalid), self.assertRaises(ValueError):
                self.prepare(header + invalid, harness)
        with self.assertRaisesRegex(ValueError, "Unknown target operation"):
            self.prepare(header.replace("gepa", "rrsi") + new, harness)

    def test_one_unavailable_component_rejects_the_whole_selection(self):
        harness = example_harness("1.18.32")
        header = 'schema = "rsi.experiment.v1"\noptimizer = "gepa"\n'
        for missing in ("custom_tools", "typo"):
            with self.assertRaisesRegex(ValueError, missing):
                self.prepare(header + f'components = ["skills", "{missing}"]', harness)
        bundle = self.prepare(header + 'components = ["system_prompt", "skills"]', harness)
        self.assertEqual({grant.component for grant in bundle.grants}, {"skills", "system_prompt"})
        self.assertTrue(all(not grant.create and not grant.delete for grant in bundle.grants))
        index = harness.source.baseline.manifest["resources"]
        index[:] = [row for row in index if row["component"] != "skills"]
        with self.assertRaisesRegex(ValueError, "Unavailable components.*skills"):
            self.prepare(header + 'components = ["skills"]', harness)

    def test_prompt_filter_does_not_grant_the_whole_agent_file(self):
        harness = example_harness("2.5.1")
        harness.source.baseline.manifest["resources"].append(
            {"component": "agent_definitions", "path": "project/.opencode/agents/build.md", "selector": []})
        bundle = self.prepare('schema = "rsi.experiment.v1"\noptimizer = "rrsi"\ncomponents = ["system_prompt"]', harness)
        self.assertEqual(len(bundle.grants), 2)
        self.assertTrue(all(grant.selector and grant.component == "system_prompt" for grant in bundle.grants))

    def test_advanced_examples_are_accepted_by_each_algorithm(self):
        text = REFERENCE.read_text()
        blocks = re.findall(r"```toml\n(.*?)```", text, re.S)
        params = [block for block in blocks if block.startswith("[parameters]")]
        targets = [block for block in blocks if block.startswith("targets =")]
        self.assertEqual((len(params), len(targets)), (2, 2))
        harness = example_harness("1.18.32")
        for name, overrides, exact in zip(("gepa", "rrsi"), params, targets):
            with self.subTest(optimizer=name):
                template = (CONFIGS / f"experiments/{name}/v1/opencode/1.18.32.example.toml").read_text()
                self.assertEqual({g.component for g in self.prepare(template, harness).grants}, {"system_prompt"})
                self.prepare(f'optimizer = "{name}"\n' + exact, harness)
                example = template + "\n" + overrides
                bundle = self.prepare(example, harness)
                spec = self.spec
                options = dict(spec.parameters)
                if spec.optimizer.image is None:
                    options["sandbox_image"] = "sha256:" + "a" * 64
                config = SimpleNamespace(native_bundle=bundle, optimizer=spec.optimizer, capture={}, parameters=options)
                with patch.object(type(spec.optimizer), "verify_source"):
                    host = spec.optimizer.host_strategy()(config, None, None)
                expected = tomllib.loads(example)["parameters"]
                self.assertEqual(host.timeout, expected.pop("timeout_seconds"))
                self.assertEqual(host.parameters, expected)
