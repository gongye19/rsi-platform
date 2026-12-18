import json
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

from rsi_platform.application.releases.versions import GitHarness
from rsi_platform.application.setup.baseline import discover, load_git_harness
from rsi_platform.integrations.harnesses.activation import runtime_identity
from rsi_platform.integrations.harnesses.bundle import BUNDLE_PROTOCOL, NativeBundle
from rsi_platform.integrations.harnesses.checkout import seed_harness
from rsi_platform.integrations.harnesses.git_manifest import (
    COMPACT_FORMAT,
    UPLOAD_FORMAT,
    restore_execution_upload,
)
from rsi_platform.integrations.harnesses.inventory import compile_edit_plan, indexed_resources
from rsi_platform.integrations.harnesses.repository import HarnessRepository
from rsi_platform.integrations.harnesses.runtimes import catalog_revision
from rsi_platform.protocols.model import ActivationRejected, Binding, InfrastructureError, digest
from rsi_platform.protocols.trace import TRACE_FORMAT
from rsi_platform.receiver import ReleaseCache, StartupRelease, checkout_status

SOURCE = "c" * 40
CONTEXT = "project/.opencode/skills/context/SKILL.md"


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
        self.repository = HarnessRepository(str(self.bare), "orders", "opencode", self.artifact)
        self.seed(self.repository, self.work, "opencode", "2.5.1", "AGENTS.md", "Original rules")
        git(self.work, "add", ".")
        git(self.work, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-m", "Seed the Orders harness")
        self.baseline = git(self.work, "rev-parse", "HEAD")
        self.ref = self.repository.release_ref("v0")
        git(self.work, "push", str(self.bare), "main", "HEAD:refs/heads/work", f"{self.baseline}:{self.ref}")
        self.snapshot = self.repository.load(self.ref, expected=self.baseline)
        self.binding = Binding("orders", "demo.v1", "invoice", "opencode", "2.5.1", BUNDLE_PROTOCOL,
                               catalog_revision("opencode", "2.5.1"), "invoice")
        self.source = GitHarness(self.repository, self.snapshot, self.ref)
        self.index = indexed_resources("opencode", "2.5.1", self.snapshot.files, self.snapshot.manifest["resources"])
        plan = compile_edit_plan(self.binding, self.snapshot.files, {"targets": [{"id": self.target}]}, native_paths=False,
                                 resources=self.index)
        self.native_bundle = NativeBundle(self.binding, self.artifact, self.snapshot.files, plan, [self.target],
                                    evidence_stage="fixture")
        self.facts = runtime_identity(self.binding, self.artifact)

    def seed(self, repo, checkout, family, version, path, content):
        source = self.root / f"native-{repo.harness_id}"
        for name, body in {path: content, CONTEXT: "Frozen context"}.items():
            native = source / name.removeprefix("project/")
            native.parent.mkdir(parents=True, exist_ok=True)
            native.write_text(body, encoding="utf-8")
        seed_harness({"business_id": repo.business_id, "harness_id": repo.harness_id,
                      "runtime": {"family": family, "version": version}}, source, checkout)

    def staging(self, text, run, *, source=None):
        source = source or self.source
        candidate = self.native_bundle.candidate_files({"project/AGENTS.md": text})
        delivery = source.stage(candidate, run, "opro", "opro.single-prompt.v1", "invoice.v1", algorithm_source=SOURCE)
        bundle = {"format": "rsi.harness-bundle.v2", "candidate": candidate.record(), "report_digest": "3" * 64,
                  "compatibility": {"git_harness": source.identity}, "git_candidate": delivery.reference(candidate.id),
                  "validation": {"state": "accepted", "baseline_mean": 0.5, "candidate_mean": 1.0, "benchmark_version": "invoice.v1"}}
        bundle["bundle_digest"] = digest(bundle)
        return candidate, delivery, bundle

    def test_business_checkout_tracks_edits_and_loaded_revision(self):
        def status():
            return checkout_status(self.work, self.baseline)
        self.assertEqual(status(), {"git_commit": self.baseline, "dirty": False})
        (self.work / "new.md").write_text("temporary")
        self.assertTrue(status()["dirty"])
        git(self.work, "add", "new.md")
        self.assertTrue(status()["dirty"])
        git(self.work, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-m", "Save")
        self.assertTrue(status()["dirty"])
        loaded = git(self.work, "rev-parse", "HEAD")
        self.assertFalse(checkout_status(self.work, loaded)["dirty"])
        (self.work / "AGENTS.md").write_text("temporary")
        self.assertTrue(checkout_status(self.work, loaded)["dirty"])

    def test_parallel_branch_uses_shared_tag_sequence_and_preserves_work(self):
        git(self.bare, "update-ref", "refs/heads/next", self.baseline)
        parallel = HarnessRepository(str(self.bare), "orders", "opencode", self.artifact, branch="next")
        source = GitHarness(parallel, self.snapshot, self.ref).start_local(self.root / "next.git", {})
        _, _, bundle = self.staging("Parallel changes", "next", source=source)
        published = source.publish(bundle, "v1")
        self.assertEqual(parallel.load_reference("refs/heads/next").commit, published.commit)
        self.assertEqual(git(self.bare, "rev-parse", "work"), self.baseline)
        _, _, working = self.staging("Work changes", "work")
        with self.assertRaisesRegex(ValueError, "Immutable"):
            self.source.publish(working, "v1")
        self.assertEqual(self.source.publish(working, "v2").ref, "refs/tags/v2")

    def test_local_experiment_preserves_remote_refs_until_manual_publish(self):
        original_refs = git(self.bare, "show-ref")
        provenance = {"candidate_storage": "local", "lock_digest": "4" * 64,
                      "optimizer_registration": "opro@v1", "benchmark_id": "invoice"}
        local = self.source.start_local(self.root / "candidates.git", provenance)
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
        names = [".opencode/skills/context/SKILL.md", "AGENTS.md", "harness.json"]
        for commit in (self.baseline, early.commit, release.commit):
            repo = local.local.repository if commit == early.commit else self.bare
            self.assertEqual(git(repo, "ls-tree", "-r", "--name-only", commit).splitlines(), names)
        header = {"format": COMPACT_FORMAT, "harness_id": "opencode",
                  "runtime": {"family": "opencode", "version": "2.5.1"}}
        self.assertEqual(json.loads(git(self.bare, "show", f"{self.baseline}:harness.json")), header)
        published = json.loads(git(self.bare, "show", f"{release.commit}:harness.json"))
        self.assertEqual(published, {**header, "experiment": {
            "run_id": "local-run", "optimizer": "opro@v1", "benchmark": {"id": "invoice", "version": "invoice.v1"},
            "baseline_commit": self.baseline, "candidate_commit": early.commit,
            "targets": [{"component": "instructions_rules", "path": "project/AGENTS.md", "selector": [],
                         "writable": True, "create": False, "delete": False}],
            "baseline_mean": 0.5, "candidate_mean": 1.0, "state": "accepted",
            "lock_digest": "4" * 64, "report_digest": bundle["report_digest"],
        }})
        seed_harness(published, self.root / "native-opencode", self.root / "new-seed")
        self.assertEqual(json.loads((self.root / "new-seed/harness.json").read_text()), header)
        self.assertEqual(git(self.bare, "for-each-ref", "refs/heads/experiments"), "")
        self.assertEqual(git(self.bare, "rev-parse", f"{release.commit}^"), self.baseline)
        loaded, _, _ = self.repository.load_execution(release.reference(candidate.id), self.facts, "fixture")
        self.assertEqual(loaded, candidate)
        self.assertEqual(self.repository.load(release.ref).manifest["origin"]["candidate_commit"], early.commit)

    def test_release_summary_must_match_the_annotated_tag(self):
        _, _, bundle = self.staging("Accepted rules", "receipt")
        release = self.source.publish(bundle, "v1")
        record = self.repository.load(release.ref).manifest
        record["origin"]["acceptance"]["candidate_mean"] = 0.25
        with patch("rsi_platform.integrations.harnesses.repository.annotated_release", return_value=record):
            with self.assertRaisesRegex(ValueError, "does not match its checkout manifest"):
                self.repository.load_reference(release.ref)

    def test_release_without_summary_remains_loadable_after_a_new_publication(self):
        _, _, bundle = self.staging("Earlier rules", "legacy")
        header = json.loads(git(self.bare, "show", f"{self.baseline}:harness.json"))
        with patch("rsi_platform.integrations.harnesses.repository.compact_manifest", return_value=header):
            previous = self.source.publish(bundle, "v1")
        _, current = self.successor(previous, "Updated rules")
        self.assertEqual(self.repository.load_reference(previous.ref).commit, previous.commit)
        summary = json.loads(git(self.bare, "show", f"{current.commit}:harness.json"))["experiment"]
        self.assertEqual(summary["run_id"], "successor")
        self.assertEqual(summary["baseline_commit"], previous.commit)

    def test_manual_publish_refuses_a_diverged_baseline(self):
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
        with self.assertRaisesRegex(ValueError, "differs from the experiment baseline"):
            next_run.publish(bundle, "v2")
        self.assertEqual(self.repository.load(self.repository.release_branch).commit, first.commit)
        self.assertEqual(git(self.bare, "tag", "-l", "v2"), "")
        self.assertEqual(next_run.replay_delivery(bundle, candidate).commit, bundle["git_candidate"]["git_commit"])

    def test_atomic_publish_does_not_overwrite_a_racing_business_push(self):
        local = self.source.start_local(self.root / "race.git", {})
        _, _, bundle = self.staging("Proposed", "race", source=local)
        original = HarnessRepository.push_release

        def race(repo, *args):
            (self.work / "AGENTS.md").write_text("Business edit")
            git(self.work, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-am", "Keep edit")
            git(self.work, "push", str(self.bare), "HEAD:refs/heads/work")
            return original(repo, *args)

        with patch.object(HarnessRepository, "push_release", race), self.assertRaisesRegex(ValueError, "advanced"):
            local.publish(bundle, "v1")
        self.assertEqual(git(self.bare, "show", "work:AGENTS.md"), "Business edit")
        self.assertEqual(git(self.bare, "tag", "-l"), "v0")
        with self.assertRaisesRegex(ValueError, "differs from the experiment baseline"):
            local.publish(bundle, "v1")

    def test_short_tags_and_offline_baseline_from_platform_release(self):
        self.assertEqual(self.repository.release_branch, "refs/heads/work")
        self.assertEqual(self.ref, "refs/tags/v0")
        with self.assertRaisesRegex(ValueError, "template"):
            HarnessRepository(str(self.bare), "orders", "opencode", branch="main")
        _, _, bundle = self.staging("Improved rules", "search")
        with self.assertRaisesRegex(ValueError, "next repository-wide"):
            self.source.publish(bundle, "v4")
        release = self.source.publish(bundle, "v1", message="Clarify adjustments")
        self.assertEqual(git(self.bare, "log", "-1", "--format=%an%n%B", release.commit),
                         "RSI Platform\nClarify adjustments\n\nRSI-Run: search")
        self.assertEqual(git(self.bare, "cat-file", "-t", "refs/tags/v1"), "tag")
        self.assertIn("RSI-Release-Manifest:", git(self.bare, "cat-file", "tag", "v1"))
        published = self.repository.load(release.commit)
        self.assertEqual(published.delivery(release.ref), release)
        local = GitHarness(self.repository, published, release.commit).start_local(self.root / "offline.git", {})
        git(self.bare, "tag", "v2", release.commit)
        with self.assertRaises(ActivationRejected):
            self.repository.load_reference("refs/tags/v2")
        self.bare.rename(self.root / "offline-remote")
        self.assertEqual(local.local.load(local.local.baseline_ref(release.commit)), published)

    def successor(self, first, text):
        snapshot = self.repository.load(first.ref)
        source = GitHarness(self.repository, snapshot, first.ref)
        plan = compile_edit_plan(self.binding, snapshot.files, {"targets": [{"id": self.target}]},
                                 native_paths=False, resources=self.index)
        self.native_bundle = NativeBundle(self.binding, self.artifact, snapshot.files, plan, [self.target],
                                         evidence_stage="fixture")
        candidate, _, bundle = self.staging(text, "successor", source=source)
        return candidate, source.publish(bundle, "v2")

    def test_platform_uploads_exact_old_commit_and_business_validates_without_git(self):
        first, pinned, _ = self.staging("First rules", "uploads")
        _, head, _ = self.staging("Later rules", "uploads")
        self.assertNotEqual(head.commit, pinned.commit)
        upload = self.source.execution_upload(pinned, first)
        self.assertEqual(upload["reference"], pinned.reference(first.id))
        self.assertEqual(upload["files"], first.native["files"])
        self.assertEqual(upload["baseline_delta"], {"project/AGENTS.md": "Original rules"})

        with patch("rsi_platform.integrations.harnesses.repository._git", side_effect=AssertionError("Business cannot access Git")):
            loaded, native_bundle, delivery = restore_execution_upload(upload, self.facts, "fixture", business_id="orders",
                                                                 harness_id="opencode")
            self.assertEqual((loaded, delivery), (first, pinned))
            native = self.root / "native-from-upload"
            native_bundle.materialize(loaded, native)
            self.assertEqual((native / "project/AGENTS.md").read_text(), "First rules")
            self.assertEqual((native / CONTEXT).read_text(), "Frozen context")

        for field, path, value in (("files", "project/AGENTS.md", "Wrong rules"),
                                   ("baseline_delta", "project/AGENTS.md", "Wrong baseline"),
                                   ("reference", "git_ref", "refs/heads/experiments/finance/opencode/runs/uploads")):
            with self.subTest(field=field):
                tampered = deepcopy(upload)
                tampered[field][path] = value
                with self.assertRaises(ActivationRejected):
                    restore_execution_upload(tampered, self.facts, "fixture", business_id="orders", harness_id="opencode")

    def test_explicit_index_stage_release_and_parallel_harness_in_one_repo(self):
        other = HarnessRepository(str(self.bare), "orders", "second", self.artifact, branch="next")
        checkout = self.root / "other-editor"
        git(self.root, "init", str(checkout))
        self.seed(other, checkout, "opencode", "2.5.1", "AGENTS.md", "Parallel rules")
        git(checkout, "add", ".")
        git(checkout, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-m", "Seed the parallel harness")
        git(checkout, "push", str(self.bare), f"HEAD:{other.release_branch}", f"HEAD:{other.release_ref('parallel-seed')}")
        parallel = other.load(other.release_ref("parallel-seed"))
        self.assertEqual(set(self.index), {self.target, f"skills:{CONTEXT}"})
        with self.assertRaisesRegex(ValueError, "Unknown native resource"):
            compile_edit_plan(self.binding, self.snapshot.files,
                              {"targets": [{"id": "skills:skills/missing/SKILL.md"}]}, native_paths=False, resources=self.index)
        candidate, staged, bundle = self.staging("Improved rules", "search")
        duplicate = GitHarness(self.repository, self.snapshot, self.ref)
        self.assertEqual(duplicate.stage(candidate, "search", "opro", "opro.single-prompt.v1", "invoice.v1", algorithm_source=SOURCE), staged)
        request = staged.reference(candidate.id)
        loaded, native_bundle, _ = self.repository.load_execution(request, self.facts, "fixture")
        self.assertEqual(loaded, candidate)
        self.assertEqual(native_bundle.files, self.snapshot.files)
        self.assertEqual(loaded.native["files"][CONTEXT], "Frozen context")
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
        self.assertEqual(other.load(other.release_branch), parallel)
        self.assertEqual(parallel.files["project/AGENTS.md"], "Parallel rules")
        with self.assertRaisesRegex(ValueError, "registered business and harness"):
            other.load(release.ref)

    def test_old_experiment_sha_survives_branch_advance_and_releases_can_roll_back(self):
        first, first_ref, first_bundle = self.staging("First candidate", "single-run")
        second, second_ref, second_bundle = self.staging("Second candidate", "single-run")
        self.assertEqual(first_ref.ref, second_ref.ref)
        self.assertEqual(git(self.bare, "rev-parse", second_ref.ref), second_ref.commit)
        self.assertEqual(git(self.bare, "rev-parse", second_ref.commit + "^1"), first_ref.commit)
        recovery = GitHarness(self.repository, self.snapshot, self.ref)
        self.assertEqual(recovery.stage(first, "single-run", "opro", "opro.single-prompt.v1", "invoice.v1", algorithm_source=SOURCE), first_ref)
        self.assertEqual(self.source.replay_delivery(first_bundle, first, first_ref.commit), first_ref)
        reloaded, _, _ = self.repository.load_execution(first_ref.reference(first.id), self.facts, "fixture")
        self.assertEqual(reloaded.native["files"]["project/AGENTS.md"], "First candidate")

        v1 = self.source.publish(first_bundle, "v1")
        with self.assertRaisesRegex(ValueError, "differs from the experiment baseline"):
            self.source.publish(second_bundle, "v2")
        second, v2 = self.successor(v1, "Second candidate")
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
        checkout = self.root / "business-harness"
        git(self.root, "clone", "--no-checkout", str(self.bare), str(checkout))
        for release, expected in ((v1, "First candidate"), (v2, "Second candidate"), (v1, "First candidate")):
            git(checkout, "switch", "--detach", release.ref)
            self.assertEqual(git(checkout, "rev-parse", "HEAD"), release.commit)
            self.assertEqual((checkout / "AGENTS.md").read_text(), expected)
            summary = json.loads((checkout / "harness.json").read_text())["experiment"]
            self.assertEqual(summary["run_id"], "single-run" if release == v1 else "successor")
            self.assertTrue((checkout / CONTEXT.removeprefix("project/")).is_file())
        (checkout / "AGENTS.md").write_text("Business rules for the next baseline", encoding="utf-8")
        git(checkout, "add", "AGENTS.md")
        git(checkout, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-m", "Change business rules")
        baseline_tag = self.repository.release_ref("baseline-r3")
        git(checkout, "push", "origin", f"HEAD:{baseline_tag}")
        successor = self.repository.load(baseline_tag)
        self.assertEqual(successor.manifest["origin"], {"stage": "baseline"})
        self.assertNotIn("experiment", successor.manifest)
        self.assertEqual(successor.files["project/AGENTS.md"], "Business rules for the next baseline")
        self.assertEqual(git(self.bare, "show", f"{v1.commit}:harness.json"),
                         git(self.bare, "show", f"{successor.commit}:harness.json"))

    def test_startup_release_pins_tags_and_keeps_last_activation_on_failure(self):
        _, _, first_bundle = self.staging("First line\r\nSecond line\r\n", "startup-first")
        first = self.source.publish(first_bundle, "v1")
        _, second = self.successor(first, "Updated rules")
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

    def test_cache_rejects_and_repairs_extra_files_and_links(self):
        _, _, bundle = self.staging("approved", "cache-check")
        self.source.publish(bundle, "v1")
        cache = ReleaseCache(self.root / "cache", "orders", "opencode", self.snapshot.manifest["runtime"], lambda _: None)
        ref = cache.sync(str(self.bare), "v1")
        files, _ = cache.load(ref)
        extra = files / "project/.opencode/agents/residual.md"
        extra.parent.mkdir(parents=True, exist_ok=True)
        extra.write_text("unapproved")
        with self.assertRaises(ActivationRejected):
            cache.load(ref)
        self.assertEqual(cache.sync(str(self.bare), "v1"), ref)
        self.assertFalse(extra.exists())
        rules = files / "project/AGENTS.md"
        outside = self.root / "outside"
        rules.rename(outside)
        rules.symlink_to(outside)
        with self.assertRaises(ActivationRejected):
            cache.load(ref)
        cache.sync(str(self.bare), "v1")
        self.assertFalse(rules.is_symlink())
        self.assertEqual(rules.read_bytes(), outside.read_bytes())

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
        candidates = [self.native_bundle.candidate_files({"project/AGENTS.md": f"Parallel candidate {number}"}) for number in (1, 2)]

        def save(candidate):
            source = GitHarness(self.repository, self.snapshot, self.ref)
            return source.stage(candidate, "parallel", "opro", "opro.single-prompt.v1", "invoice.v1", algorithm_source=SOURCE)

        with ThreadPoolExecutor(max_workers=2) as workers:
            deliveries = list(workers.map(save, candidates))
        commits = git(self.bare, "rev-list", f"{self.baseline}..{deliveries[0].ref}").splitlines()
        self.assertEqual(set(commits), {delivery.commit for delivery in deliveries})
        for candidate, delivery in zip(candidates, deliveries, strict=True):
            self.assertEqual(self.repository.load_execution(delivery.reference(candidate.id), self.facts, "fixture")[0], candidate)

    def test_namespaced_layout_still_loads_and_new_releases_are_flat(self):
        seed_ref = self.repository.release_ref("old-v0")
        checkout = self.root / "namespaced-editor"
        git(self.root, "init", str(checkout))
        namespace = checkout / "businesses/orders/opencode"

        def commit_namespaced(manifest, files, ref):
            for name, body in files.items():
                path = namespace / "files" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body, encoding="utf-8")
            (namespace / "harness.json").write_text(json.dumps(manifest), encoding="utf-8")
            git(checkout, "add", ".")
            git(checkout, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-m", "Namespaced Git layout")
            git(checkout, "push", str(self.bare), f"HEAD:{ref}")
            return git(checkout, "rev-parse", "HEAD")

        old_baseline = commit_namespaced(self.snapshot.manifest, self.snapshot.files, seed_ref)
        git(self.bare, "update-ref", self.repository.release_branch, old_baseline)
        source = GitHarness(self.repository, self.repository.load(seed_ref), seed_ref)
        local = source.start_local(self.root / "migration.git", {})
        upgraded, _, accepted = self.staging("Flat published rules", "migrate-layout", source=local)
        release = local.publish(accepted, "v1")
        self.assertEqual(git(self.bare, "rev-parse", f"{release.commit}^1"), old_baseline)
        self.assertEqual(git(self.bare, "show", f"{release.commit}:AGENTS.md"), "Flat published rules")
        self.assertEqual(git(self.bare, "ls-tree", "--name-only", release.commit), ".opencode\nAGENTS.md\nharness.json")
        self.assertEqual(self.repository.load_execution(release.reference(upgraded.id), self.facts, "fixture")[0], upgraded)

    def test_pinned_baseline_stays_available_when_branch_advances(self):
        config = ".opencode/opencode.jsonc"
        (self.work / config).write_text('''{
  // Add a reviewer while keeping the same Harness identity.
  "agents": {"reviewer": {"system": "Use https://example.invalid as a reference.",},},
}
''', encoding="utf-8")
        git(self.work, "add", config)
        git(self.work, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-m", "Configure reviewer")
        git(self.work, "push", str(self.bare), "main")
        ref = "refs/heads/main"
        advanced = self.repository.load(ref)
        self.assertIn(f"project/{config}", advanced.files)
        self.assertIn({"component": "system_prompt", "path": f"project/{config}",
                       "selector": ["agents", "reviewer", "system"]}, advanced.manifest["resources"])
        pinned = self.repository.load(ref, expected=self.baseline, baseline=True)
        source = GitHarness(self.repository, pinned, ref)
        candidate = self.native_bundle.candidate_files({"project/AGENTS.md": "Improved after branch moved"})
        delivery = source.stage(candidate, "after-advance", "opro", "opro.single-prompt.v1", "invoice.v1", algorithm_source=SOURCE)
        restored, _, _ = self.repository.load_execution(delivery.reference(candidate.id), self.facts, "fixture")
        self.assertEqual(restored, candidate)

    def test_automatic_baseline_uses_deployed_commit_and_preserves_experiment_history(self):
        first, _, first_bundle = self.staging("First release rules", "first-release")
        _, _, second_bundle = self.staging("Second release rules", "second-release")
        v1 = self.source.publish(first_bundle, "v1")
        with self.assertRaisesRegex(ValueError, "differs from the experiment baseline"):
            self.source.publish(second_bundle, "v2")
        second, v2 = self.successor(v1, "Second candidate")
        self.assertEqual(self.repository.load(self.repository.release_branch).commit, v2.commit)

        platform = self.root / "platform.toml"
        registrations = f"""schema = "rsi.platform-config.v1"
[businesses."orders@v1"]
agent_id = "orders"
deployment_revision = "demo.v1"
default_slot = "invoice"
[businesses."orders@v1".connection]
CONNECTION
[businesses."orders@v1".slots.invoice]
harness_repository = "orders-harness@v1"
harness_id = "opencode"
[harness_repositories."orders-harness@v1"]
repository = {json.dumps(str(self.bare))}
allowed_namespaces = ["orders/opencode"]
[benchmarks."invoice@v1".source]
adapter = "directory@v1"
path = "benchmark"
[workers."reflection@v1"]
mode = "fixture"
proposal_file = "proposal.txt"
"""
        platform.write_text(registrations.replace("CONNECTION", 'base_url = "http://127.0.0.1:8000"'), encoding="utf-8")
        path = self.root / "experiment.toml"
        config = 'schema = "rsi.experiment.v1"\nbusiness = "orders@v1"\nbenchmark = "invoice@v1"\n' \
                 'optimizer = "gepa@v1"\nworker = "reflection@v1"\n'
        path.write_text(config, encoding="utf-8")
        facts = {"runtime": self.facts, "evidence_stage": "native", "harness_bundle_format": UPLOAD_FORMAT,
                 "trace_format": TRACE_FORMAT, "git_harness": {"business_id": "orders", "harness_id": "opencode"},
                 "active_harness": {"git_commit": v1.commit}}

        def baseline_commit():
            return discover(path, platform_config=platform)["git_harness"]["baseline_commit"]

        with patch("rsi_platform.infrastructure.http.JsonHttp.request", return_value={
            **facts, "business_versions": {"code_commit": "moving-branch", "data_version": None, "model": {"id": "model"}},
        }):
            with self.assertRaisesRegex(ValueError, "business_versions.code_commit"):
                baseline_commit()
        with patch("rsi_platform.infrastructure.http.JsonHttp.request", return_value=facts) as request:
            self.assertEqual(baseline_commit(), v1.commit)
            request.assert_called_once()
            endpoint = Mock()
            endpoint.capabilities.return_value = facts
            platform.write_text(registrations.replace(
                "CONNECTION", 'adapter = "test-transport@v1"\nbase_url = "http://127.0.0.1:9"'), encoding="utf-8")
            with patch.dict("rsi_platform.integrations.businesses.ports._ENDPOINTS",
                            {"test-transport@v1": Mock(return_value=endpoint)}):
                request.reset_mock()
                self.assertEqual(baseline_commit(), v1.commit)
                endpoint.capabilities.assert_called_once()
                request.assert_not_called()
            platform.write_text(registrations.replace("CONNECTION", 'base_url = "http://127.0.0.1:8000"'), encoding="utf-8")

            frozen_git = first_bundle["compatibility"]["git_harness"]
            historical = load_git_harness({"repository": str(self.bare), "harness_id": "opencode"}, "orders", frozen=frozen_git)
            self.assertEqual(historical.replay_delivery(first_bundle, first, v1.ref), v1)
            for manual in (f'commit = "{v2.commit}"', 'tag = "v2"'):
                with self.subTest(manual=manual):
                    path.write_text(f"{config}[baseline]\n{manual}\n", encoding="utf-8")
                    self.assertEqual(baseline_commit(), v2.commit)
            path.write_text(config, encoding="utf-8")
            facts["active_harness"]["dirty"] = True
            with self.assertRaisesRegex(ValueError, "uncommitted"):
                baseline_commit()
            facts["active_harness"]["dirty"] = "false"
            with self.assertRaisesRegex(ValueError, "boolean"):
                baseline_commit()
            facts["active_harness"]["dirty"] = False
            self.assertEqual(baseline_commit(), v1.commit)
            facts.pop("active_harness")
            with self.assertRaisesRegex(ValueError, "active_harness.git_commit"):
                baseline_commit()

    def test_edited_release_commit_is_a_new_baseline_and_not_that_release(self):
        _, _, bundle = self.staging("Released rules", "amend")
        release = self.source.publish(bundle, "v1")
        checkout = self.root / "amend"
        git(self.root, "clone", "-q", str(self.bare), str(checkout))
        git(checkout, "fetch", "-q", "origin", release.ref)
        git(checkout, "checkout", "-q", release.commit)
        (checkout / "AGENTS.md").write_text("Hand edited rules", encoding="utf-8")
        git(checkout, "add", "AGENTS.md")
        git(checkout, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-q", "--amend", "--no-edit")
        self.assertIn("RSI-Run: amend", git(checkout, "log", "-1", "--format=%B"))
        git(checkout, "push", "-q", str(self.bare), "HEAD:refs/heads/manual")
        edited = self.repository.load("refs/heads/manual")
        self.assertTrue(edited.compact_baseline)
        self.assertEqual(edited.manifest["origin"], {"stage": "baseline"})
        self.assertEqual(edited.files["project/AGENTS.md"], "Hand edited rules")
        self.assertEqual(self.repository.load(release.ref).manifest["origin"]["stage"], "released")

    def test_sha256_repository_loads_by_branch_and_by_pinned_commit(self):
        bare, work = self.root / "sha256.git", self.root / "sha256-work"
        git(self.root, "init", "-q", "--bare", "--object-format=sha256", str(bare))
        git(self.root, "init", "-q", "--object-format=sha256", "-b", "main", str(work))
        (work / "AGENTS.md").write_text("Rules", encoding="utf-8")
        (work / "harness.json").write_text(json.dumps({
            "format": COMPACT_FORMAT, "business_id": "orders", "harness_id": "opencode",
            "runtime": {"family": "opencode", "version": "2.5.1"}}), encoding="utf-8")
        git(work, "add", ".")
        git(work, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-q", "-m", "Seed")
        git(work, "push", "-q", str(bare), "main")
        commit = git(work, "rev-parse", "HEAD")
        self.assertEqual(len(commit), 64)
        repository = HarnessRepository(str(bare), "orders", "opencode", self.artifact)
        self.assertEqual(repository.load("refs/heads/main").commit, commit)
        self.assertEqual(repository.load("refs/heads/main", expected=commit, baseline=True).files, {"project/AGENTS.md": "Rules"})

