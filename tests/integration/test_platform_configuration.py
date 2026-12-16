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

    def test_experiment_requires_the_versioned_schema_and_a_platform_configuration(self):
        path = self.root / "experiment.toml"
        path.write_text('[business]\nagent_id = "invoice"\n')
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

