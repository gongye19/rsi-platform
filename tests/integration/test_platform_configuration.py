"""Regressions around shared registration selection and isolation."""
import os
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from rsi_platform.application.experiments.lock import _behavior_digest
from rsi_platform.application.setup.platform import load_platform_config
from rsi_platform.application.setup.registrations import read_experiment
from rsi_platform.infrastructure.optimizer.reflection import ReflectionModel

CONFIGS = Path(__file__).resolve().parents[2] / "configs"


class PlatformConfigurationTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        self.enterContext(patch.dict(os.environ, clear=True))

    def config(self, name, content=""):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('schema = "rsi.platform-config.v1"\n' + content, encoding="utf-8")
        return path

    def test_entry_precedence(self):
        default = self.config("configs/platform.toml")
        recorded = self.config("recorded.toml")
        environment = self.config("environment.toml")
        explicit = self.config("explicit.toml")
        self.assertEqual(load_platform_config().path, default)
        self.assertEqual(load_platform_config(recorded=recorded).path, recorded)
        os.environ["RSI_CONFIG"] = str(environment)
        self.assertEqual(load_platform_config(recorded=recorded).path, environment)
        self.assertEqual(load_platform_config(explicit, recorded=recorded).path, explicit)
        with self.assertRaises(FileNotFoundError):
            load_platform_config(self.root / "missing.toml")

    def test_missing_registration_names_the_absent_entry(self):
        platform = self.config("platform.toml", '[defaults]\nworker = "reflection@v1"\n')
        experiment = self.root / "experiment.toml"
        experiment.write_text('''schema = "rsi.experiment.v1"
business = "invoice@v1"
benchmark = "invoice@v1"
optimizer = "gepa@v1"
''')
        with self.assertRaisesRegex(ValueError, "missing registration businesses.invoice@v1"):
            read_experiment(experiment, platform_config=platform)

    def test_short_and_explicit_selections_have_the_same_registered_identities(self):
        platform = self.root / "platform.toml"
        template = (CONFIGS / "platform.example.toml").read_text()
        platform.write_text(template)
        experiment = self.root / "experiment.toml"
        experiment.write_text('schema = "rsi.experiment.v1"\noptimizer = "gepa"\n')
        short = read_experiment(experiment, platform_config=platform)
        self.assertEqual(short.reflection_model["mode"], "chat-completions")
        self.assertEqual(short.git["harness_id"], "invoice")
        self.assertEqual(short.budget, {})
        self.assertEqual(short.registrations["benchmark"]["ref"], "invoice-payable@v2")
        platform.write_text(template + '''
mode = "chat-completions"
[defaults]
worker = "reflection@v1"
budget.max_parallel_trials = 2
budget.max_trials = 77
validation.repeats = 3
''')
        experiment.write_text('''schema = "rsi.experiment.v1"
business = "invoice@v1"
slot = "invoice"
benchmark = "invoice-payable@v2"
optimizer = "gepa@v1"
budget.max_trials = 40
''')
        explicit = read_experiment(experiment, platform_config=platform)
        self.assertEqual(explicit.registrations, short.registrations)
        self.assertEqual(explicit.parameters, short.parameters)
        self.assertEqual(explicit.budget, {"max_trials": 40, "max_parallel_trials": 2, "validation_repeats": 3})

    def test_multiple_choices_require_selection_and_explicit_benchmark_wins(self):
        platform = CONFIGS.parent / "examples/research.platform.example.toml"
        experiment = self.root / "experiment.toml"
        basic = 'schema = "rsi.experiment.v1"\noptimizer = "gepa"\n'
        experiment.write_text(basic)
        with self.assertRaisesRegex(ValueError, "Specify business"):
            read_experiment(experiment, platform_config=platform)
        experiment.write_text(basic + 'business = "nmc"\nbenchmark = "report"\n')
        spec = read_experiment(experiment, platform_config=platform)
        self.assertEqual(spec.benchmark["benchmark_id"], "fdabench-report")

    def test_short_names_cannot_silently_pick_another_version(self):
        config = self.config("platform.toml", '''
[businesses.prod]
ref = "store@v3"
[businesses."store@v2"]
''')
        platform = load_platform_config(config)
        self.assertEqual(platform.resolve_ref("businesses", "prod"), "store@v3")
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            platform.resolve_ref("businesses", "store")
        for content, error in (('[workers.one]\n[workers."one@v1"]', "duplicate registration"),
                               ('[benchmarks.demo]', "requires ref")):
            with self.assertRaisesRegex(ValueError, error):
                load_platform_config(self.config("invalid.toml", content))

    def test_extra_slots_or_workers_require_a_choice_and_do_not_change_the_business_default(self):
        platform = self.root / "platform.toml"
        self.config("platform.toml", '''
[[business]]
name = "invoice"
agent_id = "invoice-service"
deployment_revision = "invoice.v1"
url = "https://invoice.example.invalid"
benchmark = "payable"
slots = [{slot = "invoice", repo = "main"}, {slot = "other", repo = "main", harness_id = "invoice"}]
[[repo]]
name = "main"
url = "git@github.com:example/invoice-harness.git"
allowed_namespaces = ["invoice-service/invoice"]
[[benchmark]]
name = "payable"
ref = "invoice-payable@v2"
[[worker]]
name = "first"
[[worker]]
name = "second"
mode = "fixture"
proposal_file = "example.txt"
''')
        experiment = self.root / "experiment.toml"
        basic = 'schema = "rsi.experiment.v1"\noptimizer = "gepa"\n'
        for extra, key in (("", "worker"), ('worker = "second"', "slot")):
            experiment.write_text(basic + extra)
            with self.assertRaisesRegex(ValueError, f"Specify {key}"):
                read_experiment(experiment, platform_config=platform)
        experiment.write_text(basic + 'worker = "second"\nslot = "other"\n')
        spec = read_experiment(experiment, platform_config=platform)
        self.assertEqual(spec.slot, "other")
        self.assertEqual(spec.reflection_model["mode"], "fixture")
        self.assertEqual(spec.registrations["benchmark"]["ref"], "invoice-payable@v2")

    def test_flat_and_original_registration_forms_resolve_identically(self):
        platform = self.config("original.toml", '''
[storage]
state_dir = "../.rsi"
[businesses."invoice@v1"]
agent_id = "invoice-service"
deployment_revision = "invoice.v1"
connection.base_url = "https://invoice-staging.example.invalid"
connection.token_env = "RSI_INVOICE_TOKEN"
slots.invoice.harness_repository = "main@v1"
slots.invoice.expected_runtime = "opencode@1.18.32"
[harness_repositories."main@v1"]
repository = "git@github.com:example/invoice-harness.git"
allowed_namespaces = ["invoice-service/invoice"]
[benchmarks."invoice-payable@v2"]
source.path = "../examples/invoice_benchmark"
[workers."reflection@v1"]
url = "https://models.example.invalid/v1"
model = "reflection-model"
token_env = "RSI_REFLECTION_TOKEN"
''')
        experiment = self.root / "test.toml"
        experiment.write_text('schema = "rsi.experiment.v1"\noptimizer = "rrsi"\nbenchmark = "invoice-payable@v2"')
        old = read_experiment(experiment, platform_config=platform)
        new = read_experiment(experiment, platform_config=CONFIGS / "platform.example.toml")
        self.assertEqual(new.registrations, old.registrations)
        self.assertEqual(new.runtime_assertions, old.runtime_assertions)
        self.assertEqual(new.platform.entries["benchmarks"], old.platform.entries["benchmarks"])

    def test_duplicate_flat_names_and_conflicting_declarations_fail(self):
        for content in ('[[benchmark]]\nname = "b"\nref = "b@v2"\nurl = "https://example.invalid"\npath = "."',
                        '[[worker]]\nname = "one"\n[[worker]]\nname = "one"',
                        '[[worker]]\nname = "one"\n[workers.two]',
                        '[[business]]\nname = "one"\nslot = "main"\nslots = []\nrepo = "main"',
                        '[[business]]\nname = "one"\nslots = [{slot="a",repo="a"},{slot="a",repo="b"}]'):
            with self.subTest(content=content), self.assertRaises(ValueError):
                load_platform_config(self.config("invalid.toml", content))

    def test_flat_artifact_and_evidence_still_pin_the_version(self):
        platform = load_platform_config(self.config("pinned.toml", '''
[[artifact]]
ref = "rrsi@v1"
source_archive = "rrsi.tar.gz"
[[evidence]]
ref = "past@v1"
kind = "trace"
path = "trace.json"
'''))
        self.assertEqual(platform.optimizer_artifacts("rrsi@v1")["source_archive"], str(self.root / "rrsi.tar.gz"))
        self.assertEqual(platform.entries["evidence"]["past@v1"]["source"], {"path": "trace.json"})
        with self.assertRaisesRegex(ValueError, "id@version"):
            load_platform_config(self.config("invalid.toml", '[[artifact]]\nref = "rrsi"'))

    def test_a_short_name_cannot_shadow_another_registered_identity(self):
        config = self.config("names.toml", '''
[[benchmark]]
name = "invoice"
ref = "other@v2"
[[benchmark]]
name = "payable"
ref = "invoice@v1"
''')
        platform = load_platform_config(config)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            platform.resolve_ref("benchmarks", "invoice")
        self.assertEqual(platform.resolve_ref("benchmarks", "payable"), "invoice@v1")
        self.assertEqual(platform.resolve_ref("benchmarks", "other@v2"), "other@v2")

    def test_component_selection_cannot_silently_fall_back_to_all_targets(self):
        experiment = self.root / "test.toml"
        for invalid in ('components = []', 'components = "skills"', 'components = ["skills", "skills"]',
                        'components = ["skills", 1]', 'components = ["skills"]\ntarget = "id"',
                        'components = ["skills"]\n[[targets]]\nid = "other"', 'targets = []'):
            experiment.write_text('schema = "rsi.experiment.v1"\noptimizer = "rrsi"\n' + invalid)
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "components|targets"):
                read_experiment(experiment, platform_config=CONFIGS / "platform.example.toml")

    def test_experiment_rejects_unknown_schema_and_requires_a_platform_configuration(self):
        path = self.root / "experiment.toml"
        path.write_text('schema = "rsi.experiment.v999"\noptimizer = "gepa"\n')
        with self.assertRaisesRegex(ValueError, 'requires schema = "rsi.experiment.v1"'):
            read_experiment(path)
        path.write_text('schema = "rsi.experiment.v1"\nbusiness = "invoice@v1"\noptimizer = "gepa@v1"\nextra = 1\n')
        with self.assertRaisesRegex(ValueError, "unknown experiment fields: extra"):
            read_experiment(path)
        path.write_text('schema = "rsi.experiment.v1"\nbusiness = "invoice@v1"\noptimizer = "gepa@v1"\n')
        with self.assertRaisesRegex(ValueError, "No platform configuration"):
            read_experiment(path)

    def test_reflection_identity_records_the_declared_model_version(self):
        worker = {"mode": "chat-completions", "url": "http://127.0.0.1:8000", "model": "test-model",
                  "model_version": "deployment-01"}
        model = ReflectionModel(worker, max_calls=1)
        self.assertEqual(model.identity["model"], "test-model")
        self.assertEqual(model.identity["model_version"], "deployment-01")

    def test_namespace_mismatch_stops_before_contacting_business(self):
        platform = self.config("platform.toml", '''
[defaults]
worker = "reflection@v1"
[workers."reflection@v1"]
mode = "fixture"
proposal_file = "reflection.txt"
[benchmarks."invoice@v1"]
[businesses."invoice@v1"]
agent_id = "invoice"
deployment_revision = "v1"
default_slot = "current"
[businesses."invoice@v1".connection]
base_url = "http://127.0.0.1:8000"
[businesses."invoice@v1".slots.current]
harness_repository = "tenant@v1"
harness_id = "primary"
[harness_repositories."tenant@v1"]
repository = "git@github.com:example/harness.git"
allowed_namespaces = ["other/primary"]
''')
        experiment = self.root / "experiment.toml"
        experiment.write_text('''schema = "rsi.experiment.v1"
business = "invoice@v1"
benchmark = "invoice@v1"
optimizer = "gepa@v1"
''')
        with patch("rsi_platform.application.setup.baseline.business_endpoint") as connect:
            with self.assertRaisesRegex(ValueError, "does not allow Harness namespace invoice/primary"):
                read_experiment(experiment, platform_config=platform)
            connect.assert_not_called()

    def test_platform_build_ignores_comments_layout_and_docstrings(self):
        original = b'"""Module."""\ndef f(x):\n    """Doc."""\n    return x + 1\n'
        reworded = b'"""Another description."""\n# a comment\ndef f(x):\n\n    """Other doc."""\n    return x + 1  # same\n'
        self.assertEqual(_behavior_digest(original), _behavior_digest(reworded))
        self.assertNotEqual(_behavior_digest(original), _behavior_digest(original.replace(b"x + 1", b"x + 2")))

