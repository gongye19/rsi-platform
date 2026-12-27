"""Run an archived-evidence proposal through the real experiment and Git entry points."""

import hashlib
import json
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from rsi_platform.application.commands.catalog import catalog
from rsi_platform.application.commands.experiment import preflight, run_experiment
from rsi_platform.application.setup.baseline import discover
from rsi_platform.application.setup.registrations import read_experiment
from rsi_platform.integrations.harnesses.checkout import seed_harness
from rsi_platform.integrations.harnesses.repository import HarnessRepository
from rsi_platform.integrations.optimizers.host import EvidenceAnalysis
from rsi_platform.integrations.optimizers.manifests import OPTIMIZERS
from rsi_platform.protocols.model import InfrastructureError

RRSI = OPTIMIZERS["rrsi"]


class EvidenceExperimentTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.platform = self.root / "platform.toml"
        self.config = self.root / "experiment.toml"
        self.lock = self.root / "lock.json"
        self.repo = self.root / "harness.git"
        seed = self.root / "seed"
        native = self.root / "native"
        native.mkdir()
        (native / "AGENTS.md").write_text("Original invoice rules.\n", encoding="utf-8")
        self.git(self.root, "init", "--bare", str(self.repo))
        self.git(self.root, "init", str(seed))
        seed_harness({
            "business_id": "invoice", "harness_id": "primary",
            "runtime": {"family": "opencode", "version": "1.18.31"},
        }, native, seed)
        self.git(seed, "add", ".")
        self.git(seed, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost", "commit", "-m", "Harness baseline")
        repo = HarnessRepository(str(self.repo), "invoice", "primary")
        self.git(seed, "push", str(self.repo), f"HEAD:{repo.release_ref('v0')}")
        archive = self.root / "source.tar.gz"
        archive.write_bytes(b"offline protocol fixture")
        self.optimizer = replace(
            RRSI, benchmark_adapter=None, required_inputs=("trace",), optional_inputs=("expert_guidance",),
            archive_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
        )
        (self.root / "reflection.txt").write_text("Unused model fixture.", encoding="utf-8")
        trace = Path(__file__).resolve().parents[2] / "docs/external/business-trace-v2.example.json"
        self.trace = json.loads(trace.read_text(encoding="utf-8"))
        self.write_evidence("trace", [self.trace])
        self.write_evidence("expert_guidance", [{"rule": "Round the final payable amount once."}])
        self.platform.write_text(f'''schema = "rsi.platform-config.v1"
[defaults]
worker = "reflection@v1"
[defaults.budget]
max_trials = 40
max_proposals = 4
[workers."reflection@v1"]
mode = "fixture"
proposal_file = "reflection.txt"
[businesses."invoice@v1"]
agent_id = "invoice"
deployment_revision = "v1"
default_slot = "invoice"
[businesses."invoice@v1".slots.invoice]
harness_repository = "invoice@v1"
harness_id = "primary"
expected_runtime = "opencode@1.18.31"
runtime_id = "offline-invoice"
artifact_digest = "{'a' * 64}"
[harness_repositories."invoice@v1"]
repository = {json.dumps(str(self.repo))}
allowed_namespaces = ["invoice/primary"]
[optimizer_artifacts."rrsi@v1"]
source_archive = "source.tar.gz"
sandbox_image = "sha256:{'b' * 64}"
[evidence."trace@v1"]
kind = "trace"
business = "invoice@v1"
[evidence."trace@v1".source]
path = "trace.json"
[evidence."expert@v1"]
kind = "expert_guidance"
[evidence."expert@v1".source]
path = "expert_guidance.json"
''', encoding="utf-8")
        self.config.write_text('''schema = "rsi.experiment.v1"
business = "invoice@v1"
optimizer = "rrsi@v1"
evidence = ["trace@v1", "expert@v1"]
[baseline]
tag = "v0"
[[targets]]
component = "skills"
path = "skills/invoice-rounding/SKILL.md"
operation = "create_native_file"
''', encoding="utf-8")
        self.enterContext(patch("rsi_platform.application.setup.registrations.resolve_optimizer",
                                return_value=self.optimizer))
        self.enterContext(patch.object(type(self.optimizer), "host_strategy", return_value=EvidenceAnalysis))
        self.enterContext(patch("rsi_platform.application.commands.experiment.require_image"))
        self.enterContext(patch("rsi_platform.application.setup.baseline.business_endpoint",
                                side_effect=AssertionError("Archived evidence must not contact a business API")))

    def git(self, cwd, *args):
        return subprocess.check_output(["git", "-C", str(cwd), *args], stderr=subprocess.STDOUT, text=True).strip()

    def write_evidence(self, kind, items):
        path = self.root / f"{kind}.json"
        path.write_text(json.dumps({"schema": "rsi.evidence.v1", "kind": kind, "items": items}), encoding="utf-8")

    def test_evidence_only_optimizer_ignores_the_business_default_benchmark(self):
        self.platform.write_text(self.platform.read_text().replace('[businesses."invoice@v1"]',
                                 '[businesses."invoice@v1"]\nbenchmark = "payable"'))
        spec = read_experiment(self.config, platform_config=self.platform)
        self.assertIsNone(spec.benchmark)
        self.assertEqual(spec.budget, {"max_proposals": 4})
        self.config.write_text('benchmark = "payable"\n' + self.config.read_text())
        with self.assertRaisesRegex(ValueError, "does not accept a Benchmark"):
            read_experiment(self.config, platform_config=self.platform)

    def test_explicit_targets_accept_only_the_discovered_baseline_digest(self):
        signature = discover(self.config, platform_config=self.platform)["baseline_digest"]
        original = self.config.read_text()
        for value, error in ((signature, None), ("0" * 64, "BASELINE_DRIFT"), ("bad", "baseline_digest")):
            self.config.write_text(f'baseline_digest = "{value}"\n' + original)
            if error:
                with self.assertRaisesRegex(ValueError, error):
                    preflight(self.config, platform_config=self.platform)
            else:
                self.assertEqual(preflight(self.config, platform_config=self.platform)["state"], "compatible")

    def test_preflight_checks_final_encoded_startup_before_launch(self):
        with patch.object(EvidenceAnalysis, "plan", return_value={"parameters": {}, "seed_candidate": "中" * 710000}), \
                patch("rsi_platform.application.setup.config.run_guest") as launch:
            with self.assertRaisesRegex(InfrastructureError, "startup message.*limit"):
                preflight(self.config, self.lock, platform_config=self.platform)
            launch.assert_not_called()
            self.assertFalse(self.lock.exists())

    def test_trace_and_expert_guidance_propose_a_skill_without_benchmark(self):
        async def launch(optimizer, source, start, handle, **kwargs):
            self.assertNotIn("train", start)
            self.assertEqual([entry["ref"] for entry in start["evidence"]], ["trace@v1", "expert@v1"])
            trace = await handle({"operation": "evidence_item", "ref": "trace@v1", "index": 0})
            with self.assertRaisesRegex(ValueError, "outside the frozen experiment"):
                await handle({"operation": "evidence_item", "ref": "../secret", "index": 0})
            with self.assertRaisesRegex(ValueError, "Unsupported optimizer operation"):
                await handle({"operation": "evaluate"})
            advice = await handle({"operation": "evidence_item", "ref": "expert@v1", "index": 0})
            self.assertEqual(trace["request_id"], self.trace["request_id"])
            path = "skills/invoice-rounding/SKILL.md"
            return {**start["seed_candidate"], path: "---\nname: invoice-rounding\ndescription: Verify totals\n---\n"
                    + advice["rule"] + "\n"}

        refs = self.git(self.repo, "show-ref")
        planned = preflight(self.config, self.lock, platform_config=self.platform)
        self.assertEqual(planned["workflow"], "evidence")
        self.assertNotIn("benchmark", planned)
        with patch("rsi_platform.application.setup.config.run_guest", launch):
            result = run_experiment(None, self.root / "runs", "review", lock_path=self.lock)
        self.assertEqual(result["state"], "proposed")
        output = Path(result["output"])
        proposed = json.loads((output / "harness-proposal.json").read_text())
        self.assertIn("Round the final payable amount", (output / proposed["path"] /
                      "skills/invoice-rounding/SKILL.md").read_text())
        self.assertEqual(self.git(self.repo, "show-ref"), refs)
        self.assertFalse((output / "validation-report.json").exists())
        with closing(sqlite3.connect(output / "ledger.sqlite3")) as ledger:
            self.assertEqual(ledger.execute("SELECT count(*) FROM trials").fetchone()[0], 0)
            self.assertEqual(ledger.execute("SELECT benchmark_id, benchmark_version, state FROM experiments").fetchall(),
                             [(None, None, "proposed")])
        saved = json.loads((output / "experiment.lock.json").read_text())
        self.assertNotIn("benchmark", saved)
        self.assertEqual(saved["lock_digest"], planned["lock_digest"])
        self.assertTrue((output / "evidence" / (saved["evidence"][0]["digest"] + ".json")).is_file())
        (self.root / "expert_guidance.json").unlink()
        original = read_experiment(self.config, platform_config=self.platform,
                                   archived_inputs=(output / "evidence", saved["evidence"]))
        self.assertEqual([snapshot.identity for snapshot in original.inputs], saved["evidence"])
        self.assertFalse((output / "harness").exists())

    def test_expert_content_change_invalidates_prepared_lock(self):
        preflight(self.config, self.lock, platform_config=self.platform)
        self.write_evidence("expert_guidance", [{"rule": "Different advice."}])
        with self.assertRaisesRegex(ValueError, "changed since preflight: .*evidence"):
            run_experiment(None, self.root / "runs", "invalidated", lock_path=self.lock)
        self.assertFalse((self.root / "runs/invalidated").exists())

    def test_required_trace_cannot_be_replaced_with_unrelated_evidence(self):
        text = self.config.read_text().replace('["trace@v1", "expert@v1"]', '["expert@v1"]')
        self.config.write_text(text, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "missing required evidence: trace"):
            read_experiment(self.config, platform_config=self.platform)


    def test_catalog_reports_evidence_requirements_without_benchmark_adapter(self):
        with (patch("rsi_platform.application.commands.catalog.OPTIMIZERS", {"rrsi": self.optimizer}),
              patch("rsi_platform.application.commands.catalog.optimizer_versions", return_value=(self.optimizer,))):
            release = next(row for row in catalog() if row["family"] == "opencode" and row["version"] == "1.18.31")
        author = release["bundle"]["author_optimizers"]["rrsi"]
        self.assertEqual(author["evidence_inputs"], {"required": ("trace",), "optional": ("expert_guidance",)})
        self.assertNotIn("benchmark_adapter", author)
