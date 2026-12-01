"""Build public, English-only easy/medium subsets without reading reference answers."""
from __future__ import annotations

import argparse
import hashlib
import json
import tarfile
from collections import Counter
from pathlib import Path

from harnesslens.benchmarks.selection import ROOT, digest, resolve_dataset

SEED = 42
INDUSTRY = "enterprise_industry_analysis"
POLICY = "enterprise_industry_policy_analysis"
QUOTAS = {
    "easy": {"train": {INDUSTRY: 15}, "test": {INDUSTRY: 5}},
    "medium": {"train": {INDUSTRY: 8, POLICY: 7}, "test": {INDUSTRY: 2, POLICY: 3}},
}


def public_tasks(repo_root: Path) -> dict[str, dict]:
    archive = repo_root / "benchmarks/dataclaw/dataclaw-116.tar.gz"
    expected = archive.with_suffix(archive.suffix + ".sha256").read_text().strip()
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError("DataClaw archive checksum mismatch")
    with tarfile.open(archive, "r:gz") as bundle:
        # Only public questions are read. The shared host grader retains the reference answers.
        rows = [json.loads(line) for line in bundle.extractfile("tasks.jsonl") if line.strip()]
    if len(rows) != 116 or len({row["task_id"] for row in rows}) != 116:
        raise ValueError("Expected 116 unique DataClaw tasks")
    return {row["task_id"]: row for row in rows}


def annotate(row: dict) -> dict:
    category, source_id = row["task_id"].split("/", 1)
    if category not in {INDUSTRY, POLICY} or not source_id.startswith(("easy", "medium")):
        raise ValueError(f"Unexpected public source label: {row['task_id']}")
    difficulty = "easy" if source_id.startswith("easy") else "medium"
    question = row["question"].lower()
    if category == POLICY:
        workflow = "policy_applicability" if difficulty == "easy" else "policy_counts"
        topic = "policy"
    else:
        if "core competitiveness" in question:
            workflow = "competitiveness_comparison"
        elif ("registered" in question or "belong to" in question
              or question.rstrip("?").endswith("in the same industry")):
            workflow = "company_profile"
        elif "industry" in question or "nationwide" in question:
            workflow = "industry_benchmark"
        else:
            workflow = "company_metric_comparison"
        if "patent" in question:
            topic = "patents"
        elif "r&d" in question:
            topic = "research_and_development"
        elif "employee" in question:
            topic = "employees"
        elif "standard" in question or "award" in question:
            topic = "standards_and_awards"
        else:
            topic = "company_profile"
    language = "zh" if any("\u4e00" <= char <= "\u9fff" for char in row["question"]) else "en"
    return {**row, "source_category": category, "difficulty": difficulty,
            "question_language": language, "workflow": workflow, "topic": topic}


def choose(pool: list[dict], count: int, *, scope: str, difficulty: str) -> list[dict]:
    if len(pool) < count:
        raise ValueError(f"Insufficient {difficulty} {scope} tasks for the planned balance")
    remaining = list(pool)
    selected = []
    workflows, topics = Counter(), Counter()
    for _ in range(count):
        row = min(remaining, key=lambda item: (
            workflows[item["workflow"]], topics[item["topic"]],
            digest([SEED, difficulty, scope, item["task_id"]]),
        ))
        selected.append(row)
        remaining.remove(row)
        workflows[row["workflow"]] += 1
        topics[row["topic"]] += 1
    return sorted(selected, key=lambda row: row["task_id"])


def counts(rows: list[dict]) -> dict:
    return {key: dict(sorted(Counter(row[key] for row in rows).items()))
            for key in ("source_category", "difficulty", "question_language", "workflow", "topic")}


def build(repo_root: Path) -> dict[str, dict]:
    base = resolve_dataset("dataclaw", {}, repo_root=repo_root)
    tasks = {task_id: annotate(row) for task_id, row in public_tasks(repo_root).items()}
    split = json.loads((repo_root / "configs/dataclaw_split.json").read_text())
    result = {}
    for difficulty, scopes in QUOTAS.items():
        name = f"dataclaw-{difficulty}-20"
        selected = {}
        for scope, categories in scopes.items():
            selected[scope] = []
            for category, count in categories.items():
                pool = [tasks[task_id] for task_id in base[scope]
                        if tasks[task_id]["difficulty"] == difficulty
                        and tasks[task_id]["question_language"] == "en"
                        and tasks[task_id]["source_category"] == category]
                selected[scope].extend(choose(pool, count, scope=scope, difficulty=difficulty))
        manifest = {
            "schema": "rsi.benchmark-subset.v1", "benchmark": base["benchmark"],
            "name": name, "seed": SEED, "difficulty": difficulty,
            "source_revision": split["source_revision"],
            "source_fingerprint": base["source_fingerprint"],
            "sampling": "English questions only; preserve original TRAIN/TEST pools; balance available source categories, then workflow/topic coverage, with SHA-256 seed-42 tie-breaking. Use public questions only.",
            "balance_note": (
                "All original easy policy questions are Chinese; select 20 English enterprise-industry questions, balancing workflow/topic coverage."
                if difficulty == "easy" else "10 enterprise-industry and 10 policy questions."
            ),
            "prior_exposure": "Engineering subsets of the existing benchmark; earlier experiments may have exposed these questions.",
            "train": [row["task_id"] for row in selected["train"]],
            "test": [row["task_id"] for row in selected["test"]],
            "counts": {scope: counts(rows) for scope, rows in selected.items()},
        }
        result[name] = {"manifest": manifest, "rows": selected}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Verify the saved subsets without rewriting them")
    args = parser.parse_args()
    for name, dataset in build(ROOT).items():
        outputs = {ROOT / "configs/datasets" / f"{name}.json": json.dumps(
            dataset["manifest"], ensure_ascii=False, indent=2, sort_keys=True,
        ) + "\n"}
        for scope, rows in dataset["rows"].items():
            outputs[ROOT / "benchmarks/dataclaw/subsets" / name / f"{scope}.jsonl"] = "".join(
                json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows
            )
        for path, content in outputs.items():
            if args.check:
                if not path.is_file() or path.read_text() != content:
                    raise ValueError(f"Saved subset differs from its public sampling recipe: {path}")
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
        print(json.dumps({"subset": name, "train": len(dataset["rows"]["train"]),
                          "test": len(dataset["rows"]["test"]), "counts": dataset["manifest"]["counts"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
