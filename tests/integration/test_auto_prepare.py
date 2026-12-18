"""Exercise first use without a live business task, network access or a real Docker build."""
import io
import os
import socket
import subprocess
import tempfile
import time
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import URLError

from rsi_platform import cli
from rsi_platform.application.commands import experiment
from rsi_platform.application.setup.config import load_settings
from rsi_platform.application.setup.registrations import read_experiment
from rsi_platform.infrastructure.http import HttpFailure, JsonHttp
from rsi_platform.infrastructure.optimizer import sandbox
from rsi_platform.integrations.benchmarks.store import BenchmarkRegistry, MissingBenchmark
from rsi_platform.protocols.diagnostics import failure_step
from rsi_platform.protocols.model import InfrastructureError

ROOT = Path(__file__).resolve().parents[2]


class FirstUse(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.dict(os.environ, {"RSI_INVOICE_TOKEN": "", "RSI_DEBUG": ""}))
        os.environ.pop("RSI_CONFIG", None)
        self.config = Path("configs/experiment.toml")
        self.platform = Path("configs/platform.toml")
        self.platform.parent.mkdir()
        template = (ROOT / "configs/platform.example.toml").read_text()
        self.platform.write_text(template.replace("../examples/invoice_benchmark", str(ROOT / "examples/invoice_benchmark")))
        self.config.write_text((ROOT / "configs/experiments/gepa/v1/opencode/1.18.32.example.toml").read_text())
        self.spec = read_experiment(self.config)

    def failure(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(cli.main(args), 1)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(errors.getvalue().count("步骤【"), 1)
        return errors.getvalue()

    def test_default_run_imports_once_and_stops_before_submitting(self):
        with patch("rsi_platform.infrastructure.http.JsonHttp.request") as request:
            errors = self.failure("run", "--quiet")
            self.assertIn("连接业务服务", errors)
            self.assertIn("RSI_INVOICE_TOKEN", errors)
            registry = BenchmarkRegistry(self.spec.platform.benchmark_registry)
            self.assertEqual(registry.load("invoice-payable", "v2").version, "v2")
            with patch("rsi_platform.application.setup.config.entry_snapshot", side_effect=AssertionError):
                self.assertIn("RSI_INVOICE_TOKEN", self.failure("preflight"))
            request.assert_not_called()
        self.assertFalse((self.spec.platform.state_dir / "runs").exists())

    def test_replay_and_corrupt_registry_do_not_trigger_import(self):
        with patch("rsi_platform.application.setup.config.entry_snapshot") as fetch:
            with self.assertRaises(MissingBenchmark):
                load_settings(self.spec, replaying=True)
            registry = self.spec.platform.benchmark_registry
            registry.parent.mkdir(exist_ok=True)
            registry.write_bytes(b"broken database")
            self.assertIn("读取 Benchmark", self.failure("preflight"))
            fetch.assert_not_called()

    def test_cached_benchmark_does_not_hide_invalid_source_configuration(self):
        with patch("rsi_platform.infrastructure.http.JsonHttp.request") as request:
            self.assertIn("RSI_INVOICE_TOKEN", self.failure("preflight"))
            self.assertTrue(self.spec.platform.benchmark_registry.exists())
            for section in ('[[benchmark]]\nname = "payable"\nref = "invoice-payable@v2"',
                            '[benchmarks."invoice-payable@v2".source]'):
                with self.subTest(section=section):
                    self.platform.write_text('schema = "rsi.platform-config.v1"\nstorage.state_dir = "../.rsi"\n'
                                             + section + '\npath = "data"\nadapter = "http-export@v1"\n')
                    self.assertIn("adapter or fields", self.failure("preflight"))
            request.assert_not_called()

    def test_toml_and_benchmark_errors_locate_files(self):
        self.config.write_text("invalid[")
        self.assertIn(str(self.config.resolve()), self.failure("run"))
        self.config.write_text(self.spec.original)
        package = Path("benchmark")
        package.mkdir()
        (package / "benchmark.json").write_text('{"format":"rsi.benchmark.v2","splits":{"train":"a","val":"b"}}')
        (package / "a").write_text('{}\n{broken}\n')
        self.platform.write_text(self.platform.read_text().replace(str(ROOT / "examples/invoice_benchmark"), "../benchmark"))
        self.assertIn("/benchmark/a:2:", self.failure("preflight"))

    def test_source_only_downloads_to_missing_default(self):
        settings = Mock(optimizer=self.spec.optimizer, parameters=self.spec.parameters)
        with patch.object(experiment, "configured_host"), patch.object(experiment, "fetch_source") as fetch:
            experiment._prepare_optimizer(self.spec, settings)
            path = Path(self.spec.parameters["source_archive"])
            fetch.assert_called_once_with(self.spec.optimizer, path)
            path.parent.mkdir(parents=True)
            path.write_bytes(b"existing")
            experiment._prepare_optimizer(self.spec, settings)
            with self.platform.open("a") as out:
                out.write('\n[optimizer_artifacts."gepa@v1"]\nsource_archive = "/nonexistent/offline.tar.gz"\n')
            offline = read_experiment(self.config)
            settings.parameters = offline.parameters
            with self.assertRaises(FileNotFoundError) as raised:
                experiment._prepare_optimizer(offline, settings)
            self.assertIn("准备算法源码", failure_step(raised.exception) or "")
            self.assertEqual(fetch.call_count, 1)

    def test_rrsi_builds_from_packaged_recipe_only_without_override(self):
        self.config.write_text((ROOT / "configs/experiments/rrsi/v1/opencode/1.18.32.example.toml").read_text())
        spec = read_experiment(self.config)
        source = Path(spec.parameters["source_archive"])
        source.parent.mkdir(parents=True)
        source.touch()
        image = "sha256:" + "a" * 64
        settings = Mock(optimizer=spec.optimizer, parameters=spec.parameters)
        settings.host_config.return_value = spec
        with patch.object(experiment, "configured_host") as host, patch.object(experiment, "build_image", return_value=image) as build:
            experiment._prepare_optimizer(spec, settings)
            self.assertIn(b"FROM python@sha256:", build.call_args.args[0])
            self.assertEqual(host.call_args.args[0].parameters["sandbox_image"], image)
            settings.host_config.return_value = replace(spec, parameters={**spec.parameters, "sandbox_image": image})
            experiment._prepare_optimizer(spec, settings)
            build.assert_called_once()

    def test_image_pull_only_for_absent_named_digest(self):
        for reason, image, pull in (("No such image", self.spec.optimizer.image, True),
                                    ("permission denied", self.spec.optimizer.image, False),
                                    ("No such object", "sha256:" + "a"*64, False)):
            missing = subprocess.CompletedProcess([], 1, b"", reason.encode())
            ok = subprocess.CompletedProcess([], 0, b"", b"")
            with self.subTest(reason=reason), patch.object(subprocess, "run", side_effect=[missing, ok, ok]) as docker:
                if pull:
                    sandbox.require_image(SimpleNamespace(image=image))
                    self.assertEqual([call.args[0][1] for call in docker.call_args_list], ["image", "pull", "image"])
                else:
                    with self.assertRaises(InfrastructureError):
                        sandbox.require_image(SimpleNamespace(image=image))
                    docker.assert_called_once()

    def test_http_failure_is_actionable_without_token_or_response_body(self):
        http = JsonHttp("https://business.invalid", "private-value")
        with patch.object(http.opener, "open", side_effect=URLError(socket.gaierror("private-value"))):
            with self.assertRaises(HttpFailure) as raised:
                http.request("/v1/capabilities", deadline=time.monotonic()+5)
        self.assertIn("域名解析失败", str(raised.exception))
        self.assertNotIn("private-value", str(raised.exception))
        self.assertIn("凭据", str(HttpFailure(401, "GET", "/v1/capabilities")))
