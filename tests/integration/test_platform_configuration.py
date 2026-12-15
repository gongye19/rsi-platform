"""Regressions around shared registration selection and isolation."""
import os
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from rsi_platform.application.bootstrap.platform import load_platform_config
from rsi_platform.application.bootstrap.registrations import read_experiment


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

    def test_entry_precedence_and_explicit_legacy_selection(self):
        default = self.config("configs/platform.toml")
        recorded = self.config("recorded.toml")
        environment = self.config("environment.toml")
        explicit = self.config("explicit.toml")
        self.assertEqual(load_platform_config().path, default)
        self.assertEqual(load_platform_config(recorded=recorded).path, recorded)
        os.environ["RSI_CONFIG_ROOT"] = str(self.root / "legacy")
        self.assertIsNone(load_platform_config())
        os.environ["RSI_CONFIG"] = str(environment)
        self.assertEqual(load_platform_config(recorded=recorded).path, environment)
        self.assertEqual(load_platform_config(explicit, recorded=recorded).path, explicit)
        with self.assertRaises(FileNotFoundError):
            load_platform_config(self.root / "missing.toml")

    def test_missing_registry_does_not_fall_back_to_legacy_file(self):
        platform = self.config("platform.toml", '[defaults]\nworker = "reflection@v1"\n')
        legacy = self.root / "businesses/invoice/v1.toml"
        legacy.parent.mkdir(parents=True)
        legacy.write_text('schema="rsi.business-registration.v1"\nid="invoice"\nversion="v1"\n')
        os.environ["RSI_CONFIG_ROOT"] = str(self.root)
        experiment = self.root / "experiment.toml"
        experiment.write_text('''schema = "rsi.experiment.v1"
business = "invoice@v1"
benchmark = "invoice@v1"
optimizer = "gepa@v1"
''')
        with self.assertRaisesRegex(ValueError, "missing registration businesses.invoice@v1"):
            read_experiment(experiment, platform_config=platform)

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
        with patch("rsi_platform.application.bootstrap.registrations.business_endpoint") as connect:
            with self.assertRaisesRegex(ValueError, "does not allow Harness namespace invoice/primary"):
                read_experiment(experiment, platform_config=platform)
            connect.assert_not_called()
