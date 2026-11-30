import json
from pathlib import Path

import pytest

from harnesslens.benchmarks.adapters import benchmark_adapter
from harnesslens.benchmarks.dataclaw.adapter import local_model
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


def test_offline_model_endpoint(monkeypatch):
    monkeypatch.setenv("HAI_EXECUTION_BASE_URL", "https://example.com/v1")
    with pytest.raises(ValueError, match="Offline DataClaw"):
        local_model("execution")
    monkeypatch.setenv("HAI_EXECUTION_BASE_URL", "http://127.0.0.1:8000/v1")
    assert local_model("execution")["base_url"] == "http://127.0.0.1:8000/v1"
