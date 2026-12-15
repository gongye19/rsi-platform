import json
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from unittest.mock import Mock, patch

from rsi_platform.infrastructure.git import HarnessRepository, seed_harness
from rsi_platform.application.bootstrap.baseline import discover
from rsi_platform.application.bootstrap.commands import publish_bundle
from rsi_platform.application.bootstrap.config import load_settings
from rsi_platform.integrations.harnesses.activation import runtime_identity
from rsi_platform.integrations.harnesses.bundle import (
    BUNDLE_COMPONENT,
    BUNDLE_PROTOCOL,
    NativeBundle,
)
from rsi_platform.integrations.harnesses.inventory import compile_edit_plan, indexed_resources
from rsi_platform.integrations.harnesses.legacy.profiles import PROFILES
from rsi_platform.integrations.harnesses.runtimes import specs_for
from rsi_platform.integrations.harnesses.git_manifest import (
    LEGACY_FORMAT,
    UPLOAD_FORMAT,
    restore_execution_upload,
)
from rsi_platform.application.releases.versions import GitHarness
from rsi_platform.protocols.model import ActivationRejected, Binding, InfrastructureError, digest
from rsi_platform.protocols.trace import TRACE_FORMAT
from rsi_platform.receiver import ReleaseCache, StartupRelease


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], stderr=subprocess.PIPE,
                                   env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}).decode().strip()


class GitHarnessTest(unittest.TestCase):
    artifact = "a" * 64
    target = "instructions_rules:project/AGENTS.md"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.bare = self.root / "origin.git"
        self.work = self.root / "editor"
        self.bare.mkdir()
        self.work.mkdir()
        git(self.bare, "init", "--bare", "-b", "main")
        git(self.work, "init", "-b", "main")
        self.repository = HarnessRepository(str(self.bare), "orders", "opencode")
        self.seed(self.repository, "opencode", "2.4.6", "project/AGENTS.md", "instructions_rules", [], "Original rules")
        other = HarnessRepository(str(self.bare), "finance", "dsh")
        self.seed(other, "dsh", "0.2.3-alpha.4", "cordis.patch.yml", "system-prompt.personaPrefix",
                  ["system-prompt", "config", "personaPrefix"], '[{"id":"system-prompt","config":{"personaPrefix":"Finance"}}]')
        git(self.work, "add", ".")
        git(self.work, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-m", "Seed two separate harnesses")
        self.baseline = git(self.work, "rev-parse", "HEAD")
        self.ref = self.repository.release_ref("v0")
        git(self.work, "push", str(self.bare), "main", f"{self.baseline}:{self.ref}")
        self.snapshot = self.repository.load(self.ref, expected=self.baseline)
        self.binding = Binding("orders", "demo.v1", "invoice", "opencode", "2.4.6", BUNDLE_PROTOCOL,
                               digest([asdict(row) for row in specs_for("opencode", "2.4.6")]), "invoice")
        self.source = GitHarness(self.repository, self.snapshot, self.ref)
        profile = PROFILES["opro"].for_bundle()
        self.index = indexed_resources("opencode", "2.4.6", self.snapshot.files, self.snapshot.manifest["resources"])
        plan = compile_edit_plan(self.binding, self.snapshot.files, {"targets": [{"id": self.target}]}, profile, resources=self.index)
        self.adapter = NativeBundle(self.binding, self.artifact, self.snapshot.files, plan, [self.target], profile, {},
                                    evidence_stage="fixture")
        self.facts = runtime_identity(self.binding, self.artifact)

    def seed(self, repo, family, version, path, component, selector, content):
        source = self.root / repo.business_id
        native = source / path
        native.parent.mkdir(parents=True)
        native.write_text(content, encoding="utf-8")
        (source / "skills/context").mkdir(parents=True)
        (source / "skills/context/SKILL.md").write_text("Frozen context", encoding="utf-8")
        seed_harness({"business_id": repo.business_id, "harness_id": repo.harness_id,
                      "runtime": {"family": family, "version": version, "artifact_digest": self.artifact},
                      "files": [path, "skills/context/SKILL.md"],
                      "resources": [{"component": component, "path": path, "selector": selector}]}, source, self.work)

    def staging(self, text, run, *, source=None):
        source = source or self.source
        candidate = self.adapter.candidate_files({"project/AGENTS.md": text})
        delivery = source.stage(candidate, run, "opro", "opro.single-prompt.v1", "invoice.v1")
        bundle = {"format": "rsi.harness-bundle.v1", "candidate": candidate.record(), "report_digest": "3" * 64,
                  "compatibility": {"git_harness": source.identity}, "git_candidate": delivery.reference(candidate.id),
                  "validation": {"state": "accepted", "baseline_mean": 0.5, "candidate_mean": 1.0, "benchmark_version": "invoice.v1"}}
        bundle["bundle_digest"] = digest(bundle)
        return candidate, delivery, bundle

    def test_local_experiment_preserves_remote_refs_until_manual_publish(self):
        original_refs = git(self.bare, "show-ref")
        local = self.source.start_local(self.root / "candidates.git", {"candidate_storage": "local"})
        candidate, early, bundle = self.staging("Reviewed candidate", "local-run", source=local)
        _, latest, _ = self.staging("Rejected candidate", "local-run", source=local)
        self.assertNotEqual(early.commit, latest.commit)
        self.assertEqual(git(self.bare, "show-ref"), original_refs)
        self.assertEqual(local.replay_delivery(bundle, candidate, early.commit), early)
        upload = local.execution_upload(early, candidate)
        restored, _, _ = restore_execution_upload(upload, self.facts, "fixture", business_id="orders", harness_id="opencode")
        self.assertEqual(restored, candidate)
        rejected = {**bundle, "validation": {**bundle["validation"], "state": "no_upgrade"}}
        rejected["bundle_digest"] = digest({key: value for key, value in rejected.items() if key != "bundle_digest"})
        with self.assertRaisesRegex(ValueError, "accepted harness bundle"):
            local.publish(rejected, "rejected")
        self.assertEqual(git(self.bare, "show-ref"), original_refs)

        release = local.publish(bundle, "v1")
        self.assertEqual(local.publish(bundle, "v1"), release)
        self.assertEqual(self.repository.load(self.repository.release_branch).commit, release.commit)
        self.assertEqual(git(self.bare, "for-each-ref", "refs/heads/experiments"), "")
        self.assertEqual(git(self.bare, "rev-parse", f"{release.commit}^"), self.baseline)
        loaded, _, _ = self.repository.load_execution(release.reference(candidate.id), self.facts, "fixture")
        self.assertEqual(loaded, candidate)
        self.assertEqual(self.repository.load(release.ref).manifest["origin"]["candidate_commit"], early.commit)

    def test_manual_publish_keeps_a_diverged_baseline_reachable(self):
        local = self.source.start_local(self.root / "first.git", {})
        _, _, first_bundle = self.staging("First published version", "first", source=local)
        first = local.publish(first_bundle, "v1")
        git(self.work, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "--allow-empty",
            "-m", "Independent seed with the same Harness files")
        alternate = git(self.work, "rev-parse", "HEAD")
        alternate_ref = "refs/tags/independent-test-seed"
        git(self.work, "push", str(self.bare), f"{alternate}:{alternate_ref}")
        source = GitHarness(self.repository, self.repository.load(alternate_ref), alternate_ref)
        next_run = source.start_local(self.root / "second.git", {})
        candidate, _, bundle = self.staging("Second published version", "second", source=next_run)
        git(self.bare, "update-ref", "-d", alternate_ref)
        second = next_run.publish(bundle, "v2")
        self.assertEqual(self.repository.load(self.repository.release_branch).commit, second.commit)
        self.assertEqual(git(self.bare, "rev-parse", f"{second.commit}^"), first.commit)
        baseline_ref = self.repository.baseline_ref(alternate)
        self.assertEqual(git(self.bare, "rev-parse", baseline_ref), alternate)
        self.assertEqual(self.repository.load_execution(second.reference(candidate.id), self.facts, "fixture")[0], candidate)

    def test_platform_uploads_exact_old_commit_and_business_validates_without_git(self):
        first, pinned, _ = self.staging("First rules", "uploads")
        _, head, _ = self.staging("Later rules", "uploads")
        self.assertNotEqual(head.commit, pinned.commit)
        upload = self.source.execution_upload(pinned, first)
        self.assertEqual(upload["reference"], pinned.reference(first.id))
        self.assertEqual(upload["files"], first.native["files"])
        self.assertEqual(upload["baseline_delta"], {"project/AGENTS.md": "Original rules"})

        with patch("rsi_platform.infrastructure.git._git", side_effect=AssertionError("Business cannot access Git")):
            loaded, adapter, delivery = restore_execution_upload(upload, self.facts, "fixture", business_id="orders",
                                                                 harness_id="opencode")
            self.assertEqual((loaded, delivery), (first, pinned))
            native = self.root / "native-from-upload"
            adapter.materialize(loaded, native)
            self.assertEqual((native / "project/AGENTS.md").read_text(), "First rules")
            self.assertEqual((native / "skills/context/SKILL.md").read_text(), "Frozen context")

        for field, path, value in (("files", "project/AGENTS.md", "Wrong rules"),
                                   ("baseline_delta", "project/AGENTS.md", "Wrong baseline"),
                                   ("reference", "git_ref", "refs/heads/experiments/finance/opencode/runs/uploads")):
            with self.subTest(field=field):
                tampered = deepcopy(upload)
                tampered[field][path] = value
                with self.assertRaises(ActivationRejected):
                    restore_execution_upload(tampered, self.facts, "fixture", business_id="orders", harness_id="opencode")

    def test_explicit_index_stage_release_and_next_baseline_in_shared_repo(self):
        self.assertEqual(set(self.index), {self.target})
        with self.assertRaisesRegex(ValueError, "Unknown native resource"):
            compile_edit_plan(self.binding, self.snapshot.files,
                              {"targets": [{"id": "skills:skills/context/SKILL.md"}]}, PROFILES["skilladam"], resources=self.index)
        candidate, staged, bundle = self.staging("Improved rules", "search")
        duplicate = GitHarness(self.repository, self.snapshot, self.ref)
        self.assertEqual(duplicate.stage(candidate, "search", "opro", "opro.single-prompt.v1", "invoice.v1"), staged)
        request = staged.reference(candidate.id)
        loaded, adapter, _ = self.repository.load_execution(request, self.facts, "fixture")
        self.assertEqual(loaded, candidate)
        self.assertEqual(adapter.files, self.snapshot.files)
        self.assertEqual(loaded.native["files"]["skills/context/SKILL.md"], "Frozen context")
        with self.assertRaisesRegex(ActivationRejected, "exact commit"):
            self.repository.load_execution({**request, "git_commit": "b" * 40}, self.facts, "fixture")
        with self.assertRaisesRegex(ActivationRejected, "namespace"):
            self.repository.load_execution({**request, "git_commit": self.baseline}, self.facts, "fixture")
        release = self.source.publish(bundle, "v1")
        self.assertEqual(self.source.publish(bundle, "v1"), release)
        self.assertNotEqual(release.commit, staged.commit)
        self.assertEqual(self.source.replay_delivery(bundle, candidate, release.ref), release)
        self.assertEqual(self.source.replay_delivery(bundle, candidate, release.commit), release)
        reloaded, _, _ = self.repository.load_execution(release.reference(candidate.id), self.facts, "fixture")
        self.assertEqual(reloaded, candidate)
        _, _, other_bundle = self.staging("Alternate rules", "second-search")
        with self.assertRaisesRegex(ValueError, "Immutable Git harness ref"):
            self.source.publish(other_bundle, "v1")
        next_baseline = self.repository.load(release.ref)
        self.assertEqual(next_baseline.files["project/AGENTS.md"], "Improved rules")
        self.assertEqual(next_baseline.manifest["origin"]["candidate_commit"], staged.commit)
        other = HarnessRepository(str(self.bare), "finance", "dsh").load(release.ref)
        self.assertEqual(other.manifest["origin"]["stage"], "baseline")
        self.assertIn('"Finance"', other.files["cordis.patch.yml"])

    def test_old_experiment_sha_survives_branch_advance_and_releases_can_roll_back(self):
        first, first_ref, first_bundle = self.staging("First candidate", "single-run")
        second, second_ref, second_bundle = self.staging("Second candidate", "single-run")
        self.assertEqual(first_ref.ref, second_ref.ref)
        self.assertEqual(git(self.bare, "rev-parse", second_ref.ref), second_ref.commit)
        self.assertEqual(git(self.bare, "rev-parse", second_ref.commit + "^1"), first_ref.commit)
        recovery = GitHarness(self.repository, self.snapshot, self.ref)
        self.assertEqual(recovery.stage(first, "single-run", "opro", "opro.single-prompt.v1", "invoice.v1"), first_ref)
        self.assertEqual(self.source.replay_delivery(first_bundle, first, first_ref.commit), first_ref)
        reloaded, _, _ = self.repository.load_execution(first_ref.reference(first.id), self.facts, "fixture")
        self.assertEqual(reloaded.native["files"]["project/AGENTS.md"], "First candidate")

        v1 = self.source.publish(first_bundle, "v1")
        v2 = self.source.publish(second_bundle, "v2")
        branch = self.repository.release_branch
        self.assertEqual(git(self.bare, "rev-parse", branch), v2.commit)
        self.assertEqual(git(self.bare, "rev-parse", v2.commit + "^1"), v1.commit)
        self.assertEqual(git(self.bare, "rev-parse", v1.commit + "^1"), self.baseline)
        self.assertEqual(self.source.publish(first_bundle, "v1"), v1)
        with self.assertRaisesRegex(ValueError, "Immutable Git harness ref"):
            self.source.publish(second_bundle, "v1")
        self.assertEqual(git(self.bare, "rev-parse", branch), v2.commit)

        git(self.bare, "update-ref", "-d", first_ref.ref)
        reloaded_v2, _, _ = self.repository.load_execution(v2.reference(second.id), self.facts, "fixture")
        reloaded_v1, _, _ = self.repository.load_execution(v1.reference(first.id), self.facts, "fixture")
        self.assertEqual(reloaded_v2, second)
        self.assertEqual(reloaded_v1, first)
        history_ref = {**v1.reference(first.id), "git_ref": branch}
        self.assertEqual(self.repository.load_execution(history_ref, self.facts, "fixture")[0], first)
        self.assertEqual(git(self.bare, "rev-parse", branch), v2.commit)

    def test_startup_release_pins_tags_and_keeps_last_activation_on_failure(self):
        _, _, first_bundle = self.staging("First line\r\nSecond line\r\n", "startup-first")
        _, _, second_bundle = self.staging("Updated rules", "startup-second")
        first = self.source.publish(first_bundle, "v1")
        second = self.source.publish(second_bundle, "v2")
        cache = ReleaseCache(self.root / "cache", "orders", "opencode", self.snapshot.manifest["runtime"],
                             lambda candidate: self.assertEqual(candidate.binding, self.binding))

        old = cache.sync(str(self.bare), "v1")
        self.assertEqual(old["git_commit"], first.commit)
        self.assertEqual(cache.sync(str(self.bare), "v2")["git_commit"], second.commit)
        directory, _ = cache.load(old)
        self.assertEqual((directory / "project/AGENTS.md").read_bytes(), b"First line\r\nSecond line\r\n")
        self.assertEqual(cache.sync(str(self.bare), "v1"), old)
        with self.assertRaises(ActivationRejected):
            cache.sync(str(self.bare), "v0")
        with self.assertRaises(InfrastructureError):
            cache.sync(str(self.bare), "missing-release")
        self.assertEqual(cache.active(), old)

    def test_startup_release_requires_repository_and_one_version(self):
        repository = "BUSINESS_RSI_REPOSITORY"
        version = "BUSINESS_RSI_HARNESS_VERSION"
        self.assertIsNone(StartupRelease.from_environment({}))
        self.assertEqual(StartupRelease.from_environment({repository: str(self.bare), version: "v2"}),
                         StartupRelease(str(self.bare), "v2"))
        for environment in ({repository: str(self.bare)}, {version: "v2"},
                            {repository: str(self.bare), version: "refs/heads/main"}):
            with self.subTest(environment=environment), self.assertRaises(ValueError):
                StartupRelease.from_environment(environment)

    def test_two_writers_append_to_the_same_run_without_overwriting(self):
        candidates = [self.adapter.candidate_files({"project/AGENTS.md": f"Parallel candidate {number}"}) for number in (1, 2)]

        def save(candidate):
            source = GitHarness(self.repository, self.snapshot, self.ref)
            return source.stage(candidate, "parallel", "opro", "opro.single-prompt.v1", "invoice.v1")

        with ThreadPoolExecutor(max_workers=2) as workers:
            deliveries = list(workers.map(save, candidates))
        commits = git(self.bare, "rev-list", f"{self.baseline}..{deliveries[0].ref}").splitlines()
        self.assertEqual(set(commits), {delivery.commit for delivery in deliveries})
        for candidate, delivery in zip(candidates, deliveries, strict=True):
            self.assertEqual(self.repository.load_execution(delivery.reference(candidate.id), self.facts, "fixture")[0], candidate)

    def test_legacy_branches_and_tags_still_load(self):
        candidate, reference, bundle = self.staging("Legacy-compatible candidate", "legacy-check")
        snapshot = self.repository.load(reference.ref)
        manifest = {**snapshot.manifest, "format": LEGACY_FORMAT}
        legacy_ref = self.repository.legacy_experiment_ref("opro", "legacy-check", candidate.id)
        release_tag = self.repository.release_ref("old-v1")
        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary)
            self.repository.fetch(checkout, self.ref)
            legacy_sha = self.repository.create_commit(checkout, self.snapshot, manifest, snapshot.files)
            self.repository.push(checkout, legacy_sha, {legacy_ref: None})
            legacy = self.repository.read(checkout, legacy_sha)
            release_manifest = {**manifest, "origin": {**manifest["origin"], "stage": "released", "version": "old-v1",
                                                       "candidate_commit": legacy_sha, "acceptance": bundle["validation"]}}
            release_sha = self.repository.create_commit(checkout, legacy, release_manifest, snapshot.files)
            self.repository.push(checkout, release_sha, {release_tag: None})
        for ref in (legacy_ref, release_tag):
            delivery = self.repository.load(ref).delivery(ref)
            self.assertEqual(self.repository.load_execution(delivery.reference(candidate.id), self.facts, "fixture")[0], candidate)

    def test_pinned_baseline_stays_available_when_shared_branch_advances(self):
        note = self.work / "README.md"
        note.write_text("Update from another team", encoding="utf-8")
        git(self.work, "add", note.name)
        git(self.work, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-m", "Update documentation")
        git(self.work, "push", str(self.bare), "main")
        ref = "refs/heads/main"
        self.assertNotEqual(self.repository.load(ref).commit, self.baseline)
        pinned = self.repository.load(ref, expected=self.baseline, baseline=True)
        source = GitHarness(self.repository, pinned, ref)
        candidate = self.adapter.candidate_files({"project/AGENTS.md": "Improved after branch moved"})
        delivery = source.stage(candidate, "after-advance", "opro", "opro.single-prompt.v1", "invoice.v1")
        restored, _, _ = self.repository.load_execution(delivery.reference(candidate.id), self.facts, "fixture")
        self.assertEqual(restored, candidate)

    def test_automatic_baseline_uses_deployed_commit_and_preserves_experiment_history(self):
        first, _, first_bundle = self.staging("First release rules", "first-release")
        _, _, second_bundle = self.staging("Second release rules", "second-release")
        v1 = self.source.publish(first_bundle, "v1")
        v2 = self.source.publish(second_bundle, "v2")
        self.assertEqual(self.repository.load(self.repository.release_branch).commit, v2.commit)

        path = self.root / "experiment.toml"
        config = f"""[business]
agent_id = "orders"
revision = "demo.v1"
url = "http://127.0.0.1:8000"
evidence_stage = "fixture"
[runtime]
id = "invoice"
family = "opencode"
version = "2.4.6"
protocol = "{BUNDLE_PROTOCOL}"
catalog_revision = "{self.binding.catalog_revision}"
slot = "invoice"
artifact_digest = "{self.artifact}"
allowed_operations = ["{BUNDLE_COMPONENT.operation}"]
[algorithm]
name = "gepa"
[worker]
[benchmark]
adapter = "jsonl-exact"
version = "invoice.v1"
search = "train.jsonl"
sealed = "sealed.jsonl"
[[optimization.targets]]
id = "{self.target}"
[git]
repository = {json.dumps(str(self.bare))}
harness_id = "opencode"
"""
        path.write_text(config, encoding="utf-8")
        facts = {"runtime": self.facts, "evidence_stage": "fixture", "harness_bundle_format": UPLOAD_FORMAT,
                 "trace_format": TRACE_FORMAT, "git_harness": {"business_id": "orders", "harness_id": "opencode"},
                 "active_harness": {"git_commit": v1.commit}}
        with patch("rsi_platform.infrastructure.http.JsonHttp.request", return_value=facts) as request:
            self.assertEqual(discover(path)["git_harness"]["baseline_commit"], v1.commit)
            request.assert_called_once()
            request.reset_mock()
            settings = load_settings(path, legacy_replay=True, author_only=True)
            self.assertEqual(settings.git.baseline.commit, v1.commit)
            self.assertEqual(settings.adapter.files["project/AGENTS.md"], "First release rules")
            request.assert_called_once()
            endpoint = Mock()
            endpoint.capabilities.return_value = facts
            alternate = self.root / "alternate-transport.toml"
            alternate.write_text(config.replace('url = "http://127.0.0.1:8000"', 'adapter = "test-transport"'))
            with patch.dict("rsi_platform.integrations.businesses.registry._ENDPOINTS", {"test-transport": Mock(return_value=endpoint)}):
                request.reset_mock()
                self.assertEqual(discover(alternate)["git_harness"]["baseline_commit"], v1.commit)
                configured = load_settings(alternate, legacy_replay=True, author_only=True)
                self.assertIs(configured.service, endpoint.runner.return_value)
                endpoint.runner.assert_called_once_with(configured.adapter, 60, 0.25, unified_trace=True)
                request.assert_not_called()

            frozen_git = first_bundle["compatibility"]["git_harness"]
            historical = load_settings(path, legacy_replay=True, author_only=True, frozen_git=frozen_git)
            self.assertEqual(historical.git.replay_delivery(first_bundle, first, v1.ref), v1)
            facts.pop("active_harness")
            with self.assertRaisesRegex(ValueError, "active_harness.git_commit"):
                discover(path)
            for manual in (f'baseline_commit = "{v2.commit}"', f'baseline = "{v2.ref}"',
                           f'baseline = "{self.repository.release_branch}"\nbaseline_commit = "{v2.commit}"'):
                with self.subTest(manual=manual):
                    path.write_text(config + manual + "\n", encoding="utf-8")
                    request.reset_mock()
                    self.assertEqual(discover(path)["git_harness"]["baseline_commit"], v2.commit)
                    request.assert_not_called()

        path.write_text(config, encoding="utf-8")
        report = {"state": "accepted", "candidate_id": first.id}
        first_bundle.pop("bundle_digest")
        first_bundle["report_digest"] = digest(report)
        first_bundle["bundle_digest"] = digest(first_bundle)
        (self.root / "sealed-report.json").write_text(json.dumps(report), encoding="utf-8")
        bundle_path = self.root / "harness-bundle.json"
        bundle_path.write_text(json.dumps(first_bundle), encoding="utf-8")
        with patch("rsi_platform.infrastructure.http.JsonHttp.request", side_effect=AssertionError("Publish requires no live baseline")):
            publication = publish_bundle(path, bundle_path, "v3")
        self.assertEqual(publication["baseline_commit"], self.baseline)
        self.assertEqual(self.repository.load(self.repository.release_branch).commit, publication["git_commit"])
