"""Curated laptop subsets keep their labels, held-out boundary and frozen receipts."""
import json
from collections import Counter
from pathlib import Path

import pytest

from harnesslens.benchmarks.benchmark_splits import load_benchmark_split
from harnesslens.benchmarks.selection import (
    ENV,
    configure_selection,
    dataset_options,
    resolve_dataset,
)
from harnesslens.service.config import invocation, load_profile
from harnesslens.service.settings import profile_preview, snapshot_profile
from scripts.prepare_dataclaw_subsets import INDUSTRY, POLICY, build

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def isolate_selection(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv("HAI_BENCHMARK_CONFIG", raising=False)


def test_saved_public_subsets_reproduce_and_cover_40_unique_tasks():
    seen = set()
    original = load_benchmark_split("dataclaw", apply_selection=False)
    for name, dataset in build(ROOT).items():
        manifest = json.loads((ROOT / "configs/datasets" / f"{name}.json").read_text())
        assert manifest == dataset["manifest"]
        assert manifest["source_revision"] == "32e138750ceba41b47290211403ad1781d5e1971"
        rows = []
        for scope, size in (("train", 15), ("test", 5)):
            path = ROOT / "benchmarks/dataclaw/subsets" / name / f"{scope}.jsonl"
            saved = [json.loads(line) for line in path.read_text().splitlines()]
            assert saved == dataset["rows"][scope]
            assert len(saved) == size
            assert [row["task_id"] for row in saved] == manifest[scope]
            assert set(manifest[scope]) <= set(getattr(original, scope))
            assert all(set(row) == {"task_id", "question", "difficulty", "source_category",
                                    "question_language", "workflow", "topic"} for row in saved)
            assert all(row["difficulty"] == manifest["difficulty"] for row in saved)
            assert all(row["question_language"] == "en" for row in saved)
            assert all(not any("\u4e00" <= char <= "\u9fff" for char in row["question"]) for row in saved)
            rows.extend(saved)
        ids = {row["task_id"] for row in rows}
        assert len(ids) == 20 and not ids & seen
        seen.update(ids)
        category = Counter(row["source_category"] for row in rows)
        language = Counter(row["question_language"] for row in rows)
        assert language == {"en": 20}
        if manifest["difficulty"] == "easy":
            assert category == {INDUSTRY: 20}
        else:
            assert category == {INDUSTRY: 10, POLICY: 10}
    assert len(seen) == 40


@pytest.mark.parametrize("difficulty", ["easy", "medium"])
def test_profile_and_child_processes_keep_exact_curated_ids(difficulty, tmp_path, monkeypatch, model_tables):
    name = f"dataclaw-{difficulty}-20"
    settings = {"subset": name, "domain": "all", "train_count": 15, "test_count": 5}
    chosen = resolve_dataset("dataclaw", settings, mode="train", full_evaluation=True)
    profile = load_profile(ROOT / "configs/experiments" / f"{name}.toml")
    assert profile["dataset_selection"] == chosen
    options = dataset_options("dataclaw", subset=name)
    assert (options["train_available"], options["test_available"]) == (15, 5)
    assert not set(chosen["train"]) & set(chosen["test"])
    manifest = json.loads((ROOT / "configs/datasets" / f"{name}.json").read_text())
    assert chosen["train"] == manifest["train"] and chosen["test"] == manifest["test"]
    source = tmp_path / "runtime.toml"
    source.write_text('schema="harnesslens.experiment.v1"\nbenchmark="dataclaw"\n' + model_tables)
    frozen = snapshot_profile(source, {"dataset": settings, "full_evaluation": True}, tmp_path / "job", tmp_path)
    assert profile_preview(frozen, tmp_path)["dataset"]["subset"] == name
    _, env = invocation(load_profile(frozen), "curated-fixture")
    monkeypatch.setenv(ENV, env[ENV])
    for mode in ("train", "test_baseline", "test_candidate"):
        assert configure_selection("dataclaw", run_root=tmp_path / mode, mode=mode) == chosen
        split = load_benchmark_split("dataclaw")
        assert list(split.train) == chosen["train"] and list(split.test) == chosen["test"]


@pytest.mark.parametrize("subset", ["../dataclaw_split", "", None, "missing-subset"])
def test_unregistered_subset_cannot_be_used(subset):
    with pytest.raises(ValueError):
        resolve_dataset("dataclaw", {"subset": subset})


@pytest.mark.parametrize("change", ["heldout", "duplicate", "source", "benchmark", "frozen"])
def test_changed_curated_manifest_is_rejected(change, tmp_path):
    name = "dataclaw-easy-20"
    raw = {"subset": name}
    chosen = resolve_dataset("dataclaw", raw)
    manifest = json.loads((ROOT / "configs/datasets" / f"{name}.json").read_text())
    if change == "heldout":
        manifest["train"][0] = manifest["test"][0]
    elif change == "duplicate":
        manifest["train"][0] = manifest["train"][1]
    elif change == "source":
        manifest["source_fingerprint"] = "changed"
    elif change == "benchmark":
        manifest["benchmark"] = "crm"
    else:
        manifest["train"].pop()
        raw["frozen"] = chosen
    path = tmp_path / "configs/datasets" / f"{name}.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        resolve_dataset("dataclaw", raw, repo_root=tmp_path)
