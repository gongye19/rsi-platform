"""Select Workflow revisions locally, split in RSI and freeze before the experiment."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from rsi_platform.integrations.benchmarks.contracts import PACKAGE_FORMAT
from rsi_platform.integrations.benchmarks.snapshot import RegisteredBenchmark
from rsi_platform.protocols.model import digest
from rsi_platform.protocols.validation import required_text


REVIEW_STATUSES = {"all": (None, "没问题", "有问题"), "approved": ("没问题",),
                   "unreviewed": (None,), "rejected": ("有问题",)}


def review_filter(options: dict) -> str:
    """Read one filter, including existing experiments with a boolean selector."""
    if "reviewed_only" in options:
        if "review_status" in options or type(options["reviewed_only"]) is not bool:
            raise ValueError("Use one review_status filter")
        return "approved" if options["reviewed_only"] else "all"
    status = options.get("review_status", "all")
    if not isinstance(status, str) or status not in REVIEW_STATUSES:
        raise ValueError("review_status must be all, approved, unreviewed or rejected")
    return status


def fetch_snapshot(
    database: Path,
    name: str,
    business: str,
    version_id: int,
    *,
    review_status: str = "all",
    case_revisions: dict[str, int] | None = None,
    validation_case_ids: list[str] | None = None,
) -> RegisteredBenchmark:
    """预检只读一次 cases。使用正常的 SQLite 读事务，以便读到 WAL 中的已提交记录。"""
    uri = database.resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            rows = [
                dict(row, rubric=json.loads(row["rubric"]))
                for row in db.execute(
                    """SELECT id, revision, task_id, version_id, question, rubric, decision, reviewed_at
                       FROM cases WHERE version_id = ? ORDER BY id, revision""",
                    (version_id,),
                )
            ]
    except sqlite3.Error as exc:
        raise ValueError(f"无法只读访问 Workflow 数据库 {database} 的 cases 表：{exc}") from exc
    return freeze(
        name,
        business,
        version_id,
        rows,
        review_status=review_status,
        case_revisions=case_revisions,
        validation_case_ids=validation_case_ids,
    )


def select_cases(rows, version_id, review_status="all", case_revisions=None):
    """每题默认取最新修订，可逐题指定。确定修订后才筛核验状态。"""
    if type(version_id) is not int or not 0 < version_id < 2**63:
        raise ValueError("Expected one positive source_version_id")
    if not isinstance(review_status, str) or review_status not in REVIEW_STATUSES:
        raise ValueError("Invalid review_status")
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise ValueError("Invalid Workflow case list")
    pins = {} if case_revisions is None else case_revisions
    if not isinstance(pins, dict) or any(
        not isinstance(k, str) or not k.strip() or type(v) is not int or v < 1 for k, v in pins.items()
    ):
        raise ValueError("case_revisions must map case IDs to positive revision numbers")
    chosen = {}
    seen = set()
    for row in rows:
        source = row.get("version_id")
        if source is None:  # Historical rows awaiting source backfill.
            continue
        if type(source) is not int or source <= 0:
            raise ValueError("Invalid Workflow source_version_id")
        if source != version_id:
            continue
        key, rev = row.get("id"), row.get("revision")
        if (not isinstance(key, str) or not key.strip() or type(rev) is not int or rev < 1
                or (key, rev) in seen):
            raise ValueError("Invalid or duplicate Workflow case revision")
        seen.add((key, rev))
        if key in pins and pins[key] != rev:
            continue
        if key not in chosen or chosen[key]["revision"] < rev:
            chosen[key] = row
    result = []
    for row in chosen.values():
        if "decision" not in row or row["decision"] not in REVIEW_STATUSES["all"]:
            raise ValueError("Invalid Workflow review decision")
        if row["decision"] in REVIEW_STATUSES[review_status]:
            required_text(row, "question")
            result.append(row)
    missing = pins.keys() - {row["id"] for row in result}
    if missing:
        raise ValueError(f"case_revisions unavailable for this source_version_id and review_status: {sorted(missing)}")
    return result


def freeze(
    name: str,
    business: str,
    version_id: int,
    rows: list[dict],
    *,
    review_status: str = "all",
    case_revisions: dict[str, int] | None = None,
    validation_case_ids: list[str] | None = None,
) -> RegisteredBenchmark:
    rows = select_cases(rows, version_id, review_status, case_revisions)
    if not rows:
        raise ValueError(f"No Workflow cases for source_version_id={version_id}, review_status={review_status}")
    seen = {row["id"] for row in rows}
    # Keep identical public inputs together. Sorting by digest makes the partition
    # independent of query order and avoids assigning by user or creation time.
    groups = {}
    for row in rows:
        groups.setdefault(digest(row["question"]), []).append(row["id"])
    if len(groups) < 2:
        raise ValueError("RSI needs at least two distinct inputs after source_version_id and review_status filtering to avoid overlap")
    if validation_case_ids is None:
        chosen = sorted(groups)[: max(1, round(len(groups) / 5))]
        validation = {key for group in chosen for key in groups[group]}
    else:
        validation = set(validation_case_ids)
        if not validation or not validation < seen:
            raise ValueError("validation_case_ids must be a nonempty proper subset of selected cases")
    splits = {"train": [], "val": []}
    for row in sorted(rows, key=lambda r: r["id"]):
        split = "val" if row["id"] in validation else "train"
        splits[split].append(
            {
                "id": row["id"],
                "split": split,
                "public": {"question": row["question"]},
                "expected": {
                    key: row.get(key)
                    for key in ("task_id", "revision", "version_id", "rubric", "decision", "reviewed_at")
                },
            }
        )
    selection = {"review_status": review_status}
    if case_revisions:
        selection["case_revisions"] = dict(case_revisions)
    if validation_case_ids is not None:
        selection["validation_case_ids"] = sorted(validation)
    version = "wf-" + digest([business, splits, selection, "mock_rubric.v1"])
    manifest = {
        "format": PACKAGE_FORMAT,
        "benchmark_id": name,
        "version": version,
        "splits": {s: s + ".jsonl" for s in splits},
        "grading": {"method": "mock_rubric"},
        "context": {"business_id": business, **selection},
    }
    return RegisteredBenchmark.from_source(manifest, splits)
