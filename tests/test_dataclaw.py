import json
from pathlib import Path

import pytest

from harnesslens.benchmarks.adapters import benchmark_adapter
from harnesslens.benchmarks.dataclaw.adapter import _model_fingerprint
from harnesslens.benchmarks.dataclaw.scorer import grade_answer
from harnesslens.benchmarks.selection import dataset_options


ROOT = Path(__file__).resolve().parents[1]


def test_frozen_split_single_pool_and_private_references(tmp_path, monkeypatch):
    monkeypatch.setenv("HAI_DATACLAW_ROOT", str(tmp_path))
    adapter = benchmark_adapter(ROOT, "dataclaw")
    split = adapter.split()
    assert (len(split.train), len(split.test)) == (81, 35)
    assert len(set(split.train + split.test)) == 116
    assert [domain["id"] for domain in dataset_options("dataclaw")["domains"]] == ["all"]
    task_id = split.train[0]
    (tmp_path / "tasks.jsonl").write_text(json.dumps({"task_id": task_id, "question": "Question"}))
    (tmp_path / "references.jsonl").write_text(json.dumps({"task_id": task_id, "answer": "Yes"}))
    (tmp_path / "database.duckdb").write_bytes(b"database fixture")
    (tmp_path / "companies.json").write_text("[]")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    invocation = adapter.prepare_task(workspace, task_id, {})
    assert invocation["prompt"].startswith("Question")
    assert "Use the local data snapshot only" in invocation["prompt"]
    assert "Do not use the web" in invocation["prompt"]
    assert not invocation.get("ports")
    assert {p.name for p in (workspace / "source").iterdir()} == {
        "dataclaw.py", "task.json", "database.duckdb", "companies.json",
    }
    assert json.loads((workspace / "source/task.json").read_text()) == {"task_id": task_id, "question": "Question"}
    assert (workspace / "source/database.duckdb").stat().st_ino != (tmp_path / "database.duckdb").stat().st_ino
    assert adapter.grade(task_id, "是")["reward"] == 1
    with pytest.raises(ValueError, match="only receive TRAIN"):
        adapter.explorer_input([split.test[0]])


@pytest.mark.parametrize(
    "expected, actual, reward",
    [
        (-483.0, "-483", 1),
        (1.04, "1.05", 0),
        (1.04, "1.04%", 0),
        (1.04, "1e999", 0),
        ("否", "No.", 1),
        ("Equal", "Both", 0),
        ("Zhong Ji Co., Ltd.", "zhong ji co ltd", 1),
    ],
)
def test_local_scoring(expected, actual, reward):
    assert grade_answer(expected, actual) == reward


@pytest.mark.parametrize(("role", "endpoint"), [
    ("execution", "https://execution.example/v1"),
    ("analysis", "https://analysis.example/v1"),
    ("execution", "http://127.0.0.1:8000/v1"),
])
def test_dataclaw_accepts_standard_model_connections(monkeypatch, role, endpoint):
    prefix = f"HAI_{role.upper()}"
    monkeypatch.setenv(prefix + "_BASE_URL", endpoint)
    monkeypatch.setenv(prefix + "_MODEL", "provider/model")
    monkeypatch.setenv(prefix + "_API", "chat_completions")
    monkeypatch.setenv(prefix + "_API_KEY", "secret")
    assert _model_fingerprint(role) == {
        "base_url": endpoint, "model": "provider/model", "api": "chat_completions",
    }


def test_public_comparison_labels_are_explicit_without_gold_or_question_mapping():
    from harnesslens.benchmarks.dataclaw.adapter import CONTRACT
    assert 'Submission contract v3' in CONTRACT
    assert 'NOT the winning' in CONTRACT
    assert 'literal label industry' in CONTRACT
    assert 'generic trailing word "industry" or "sector"' in CONTRACT
    assert 'FDA' not in CONTRACT and 'easy001' not in CONTRACT
    # The scorer is still strict; the public protocol specifies the output, not a
    # post-hoc cleanup from reference answers or a relaxed semantic judge.
    assert grade_answer('Fictional Company', 'Fictional Company') == 1
    assert grade_answer('Fictional Company', 'the total number of patents of Fictional Company') == 0


def test_comparison_namespace_does_not_relax_the_scalar_scorer():
    assert grade_answer('industry', 'industry') == 1
    assert grade_answer('industry', 'the industry median') == 0
    assert grade_answer('Synthetic Category', 'Synthetic Category industry') == 0
    assert grade_answer('Equal', 'Equal') == 1
