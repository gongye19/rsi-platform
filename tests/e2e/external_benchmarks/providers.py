"""Expose the original HarnessLens task assets and graders without changing their scoring."""

import base64
import hashlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, urlsplit

import httpx

from harnesslens.benchmarks.dataclaw import client as dataclaw_client
from harnesslens.benchmarks.dataclaw.adapter import DataClawAdapter, verify_assets
from harnesslens.benchmarks.fdabench import tools as fda_tools
from harnesslens.benchmarks.fdabench.adapter import FDABenchAdapter
from harnesslens.core.config import repo_root
from rsi_platform.integrations.benchmarks.graders.remote import FORMAT, blob_digest, retry_delay, wire_digest
from rsi_platform.infrastructure.files import write_json
from service_http import DATASET_VERSION, RequestError

DATASETS = {"dataclaw": ("dataclaw-medium-20", DataClawAdapter),
            "fdabench": ("fdabench-medium-20", FDABenchAdapter)}
_REPORT_ID = "submitted-report"
_REPORT_TYPE = "text/plain"
_RETRY_GRADE_STATUS = {408, 429, 500, 502, 503, 504}
_INVALID_JUDGE_SCORE = {"Judge must return exactly one allowed numeric score", "Invalid dimension score"}


def grade_fda(adapter, case_id, answer, root):
    # The original scorer keeps completed dimensions in this trial's checkpoint.
    retried_score = False
    for attempt in range(3):
        try:
            return adapter.grade_for_trial(case_id, answer, root)
        except ValueError as exc:
            if retried_score or attempt == 2 or str(exc) not in _INVALID_JUDGE_SCORE:
                raise
            retried_score = True
        except httpx.HTTPStatusError as exc:
            if attempt == 2 or exc.response.status_code not in _RETRY_GRADE_STATUS:
                raise
            time.sleep(min(60, retry_delay(exc.response.headers.get("Retry-After"), 2 ** (attempt + 1))))
        except (httpx.TimeoutException, httpx.NetworkError):
            if attempt == 2:
                raise
            time.sleep(2 ** (attempt + 1))


def file_stamp(path):
    stat = path.stat()
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def digest_file(path):
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


class Dataset:
    def __init__(self, name, subset_path=None):
        self.name = name
        self.root = repo_root()
        self.id, factory = DATASETS[name]
        self.adapter = factory(self.root)
        self.subset_path = subset_path if subset_path is not None else self.root / "configs" / "datasets" / f"{self.id}.json"
        source = json.loads(self.subset_path.read_text())
        original = self.adapter.split()
        if subset_path is None:
            self.version = DATASET_VERSION
            splits = {"train": source["train"], "val": source["test"]}
            if (len(splits["train"]), len(splits["val"])) != (15, 5):
                raise ValueError("The historical Medium 20 subset requires 15 train and 5 val cases")
        else:
            self.id, self.version = source["benchmark_id"], source["version"]
            splits = {name: source[name] for name in ("train", "val")}
        train, val = map(set, (splits["train"], splits["val"]))
        if (not train or not val or len(train) != len(splits["train"]) or len(val) != len(splits["val"])
                or train & val or train - set(original.train) or val - set(original.test)):
            raise ValueError("The prepared Benchmark subset must preserve the original split")
        self.splits = {"train": sorted(train), "val": sorted(val)}
        self.cases = {key: self.public_task(key) for ids in self.splits.values() for key in ids}
        if name == "dataclaw":
            root = self.adapter.data_root
            marker = root / "verified-assets.json"
            execution_assets = [root / name for name in ("database.duckdb", "companies.json", "tasks.jsonl")]
            execution_assets.append(Path(dataclaw_client.__file__))
            environment_hashes = {path.name: digest_file(path) for path in execution_assets}
        else:
            root = self.adapter.data_root
            marker = root / "metadata" / "verified-assets.json"
            execution_assets = [marker, self.adapter.index, Path(fda_tools.__file__), root / "tasks/tasks.jsonl"]
            environment_hashes = {path.name: digest_file(path) for path in execution_assets}
            execution_assets.extend(sorted((root / "databases").glob("*.sqlite")))
        self.environment = wire_digest(environment_hashes)
        self.execution_stamps = {path: file_stamp(path) for path in execution_assets}
        self.assets_digest = digest_file(marker)

    def verify_execution_assets(self):
        if any(file_stamp(path) != expected for path, expected in self.execution_stamps.items()):
            raise ValueError("The Benchmark execution environment changed")

    def public_task(self, key):
        task = self.adapter.public_task(key)
        return {**task, "question": task["query"]} if self.name == "fdabench" else task

    def manifest(self):
        if self.name == "dataclaw":
            verify_assets(self.adapter.data_root, self.adapter.split_path)
            scorer = self.root / "harnesslens/benchmarks/dataclaw/scorer.py"
            evaluator = digest_file(scorer)
            references = self.adapter.data_root / "references.jsonl"
        else:
            self.adapter._resources()
            evaluator = "sha256:" + self.adapter._get_judge().identity
            references = self.adapter.data_root / "evaluation/references.jsonl"
        self.reference_stamp = file_stamp(references)
        self.references = references
        self.evaluator = evaluator
        cases = {split: [{"case_id": key, "public_input": self.cases[key]} for key in ids]
                 for split, ids in self.splits.items()}
        manifest = {"format": FORMAT, "benchmark_id": self.id, "version": self.version,
                    "dataset_digest": wire_digest({"assets": self.assets_digest, "subset": digest_file(self.subset_path),
                                                   "references": digest_file(references), "splits": self.splits}),
                    "evaluator_digest": evaluator,
                    "splits": {split: {"count": len(rows), "sha256": wire_digest(rows)} for split, rows in cases.items()},
                    "input_schema": {"type": "object", "required": ["task_id", "question"],
                                     "properties": {"task_id": {"type": "string"}, "question": {"type": "string"}}},
                    "output_media_type": "text/plain", "score_kind": "binary" if self.name == "dataclaw" else "continuous",
                    "environment_revision": self.environment}
        if self.name == "fdabench":
            manifest.update(success_threshold=1, required_evidence=[{"kind": "attachment", "id": _REPORT_ID, "media_type": _REPORT_TYPE}])
        return {**manifest, "benchmark_digest": wire_digest(manifest)}, cases

    def grade(self, case_id, result, root):
        self.verify_execution_assets()
        if file_stamp(self.references) != self.reference_stamp:
            raise ValueError("The frozen Benchmark reference file changed")
        answer = result["output"]
        if self.name == "fdabench":
            report, = [entry for entry in result["evidence"] if entry["id"] == _REPORT_ID]
            answer = base64.b64decode(report["content_b64"], validate=True).decode("utf-8")
            if answer != result["output"]:
                raise ValueError("FDA report evidence and final output differ")
            scored = grade_fda(self.adapter, case_id, answer, root)
            metrics = {key: value["score"] for key, value in scored["dimensions"].items()}
            reason = "FDA rubric scores by dimension: " + ", ".join(f"{key}={score:g}" for key, score in metrics.items())
        else:
            scored = self.adapter.grade(case_id, answer)
            metrics = {"pass": scored["reward"]}
            reason = "Answer satisfied the DataClaw scorer" if scored["reward"] else "Submitted answer did not satisfy the DataClaw scorer"
        if "sha256:" + scored["validator_sha256"] != self.evaluator:
            raise ValueError("Original scorer identity differs from the frozen evaluator")
        return {"score": scored["reward"], "metrics": metrics, "reason": reason}


class BenchmarkService:
    def __init__(self, dataset, tokens, root, parallel):
        self.dataset, self.tokens, self.root = dataset, tokens, root
        self.manifest, self.cases = dataset.manifest()
        self.base = f"/v1/benchmarks/{dataset.id}/versions/{self.manifest['version']}"
        self.executor = ThreadPoolExecutor(max_workers=parallel)
        self.lock = Lock()
        for saved in self.root.glob("*/job.json"):
            job = json.loads(saved.read_bytes())
            if job["state"] in {"queued", "running"}:
                job.update(state="failed", problem={"code": "grader_interrupted",
                           "message": "The grading service restarted before writing a terminal result", "retryable": True})
                write_json(saved, job)

    def check_split(self, split):
        if split not in self.cases:
            raise RequestError(422, "invalid_split", "This Benchmark provides train and val")

    def handle(self, handler, scope):
        route = urlsplit(handler.path)
        path = route.path.removeprefix(self.base) if route.path.startswith(self.base + "/") else None
        if handler.command == "GET" and path == "/manifest":
            handler.reply(200, self.manifest)
        elif handler.command == "GET" and path == "/cases":
            query = parse_qs(route.query)
            split = query["split"][0]
            self.check_split(split)
            if query["benchmark_digest"][0] != self.manifest["benchmark_digest"]:
                raise RequestError(409, "version_changed", "Benchmark digest differs")
            self.page(handler, scope, split, query)
        elif handler.command == "POST" and path == "/grades":
            self.submit(handler, scope)
        elif handler.command == "GET" and path and re.fullmatch(r"/grades/[a-f0-9]{64}", path):
            root = self.root / path.rsplit("/", 1)[1]
            if not (root / "job.json").is_file():
                raise RequestError(404, "unknown_grade", "Scoring job not found")
            job = json.loads((root / "job.json").read_bytes())
            self.check_split(job["split"])
            handler.reply(200, job)
        else:
            raise RequestError(404, "missing_route", "Unknown Benchmark operation")

    def page(self, handler, scope, split, query):
        rows = self.cases[split]
        limit = int(query.get("limit", ["100"])[0])
        if not 1 <= limit <= 200:
            raise ValueError("Invalid Benchmark page size")
        offset = 0
        if "cursor" in query:
            index, signature = query["cursor"][0].split(".", 1)
            offset = int(index)
            if not 0 < offset < len(rows) or self.cursor(split, scope, offset) != f"{offset}.{signature}":
                raise ValueError("Invalid Benchmark cursor")
        end = min(offset + limit, len(rows))
        handler.reply(200, {"benchmark_digest": self.manifest["benchmark_digest"], "split": split,
                            "cases": rows[offset:end], "next_cursor": self.cursor(split, scope, end) if end < len(rows) else None})

    def cursor(self, split, scope, offset):
        import hmac
        tag = hmac.new(self.tokens[scope].encode(), f"{self.manifest['benchmark_digest']}/{split}/{offset}".encode(),
                       hashlib.sha256).hexdigest()
        return f"{offset}.{tag}"

    def submit(self, handler, scope):
        request = handler.payload()
        split = request["split"]
        self.check_split(split)
        if request["case_id"] not in self.dataset.splits[split]:
            raise ValueError("Unexpected case in this split")
        fields = ("benchmark_digest", "evaluator_digest", "environment_revision")
        if any(request.get(key) != self.manifest[key] for key in fields):
            raise RequestError(409, "version_changed", "Scoring request targets different frozen inputs")
        result = request["result"]
        self.verify_result(request["result_digest"], result)
        key = handler.headers.get("Idempotency-Key")
        if not key or key != request["evaluation_id"]:
            raise ValueError("Scoring requires an idempotency key matching evaluation_id")
        grade_id = wire_digest({"key": key, "scope": scope})[7:]
        root = self.root / grade_id
        with self.lock:
            if (root / "job.json").exists():
                if json.loads((root / "identity.json").read_bytes())["request_digest"] != wire_digest(request):
                    raise RequestError(409, "idempotency_conflict", "Scoring request differs from the original")
                job = json.loads((root / "job.json").read_bytes())
            else:
                write_json(root / "identity.json", {"request_digest": wire_digest(request)})
                job = {key: request[key] for key in ("evaluation_id", "benchmark_digest", "evaluator_digest", "case_id", "split")}
                job.update(grade_id=grade_id, state="queued")
                write_json(root / "job.json", job)
                self.executor.submit(self.finish, job, request, root)
        handler.reply(200 if job["state"] in {"completed", "failed"} else 202, job)

    def verify_result(self, expected, result):
        if not isinstance(result["output"], str) or result["media_type"] != self.manifest["output_media_type"]:
            raise ValueError("Invalid final business output")
        expected_evidence = {(item["kind"], item["id"]): item for item in self.manifest.get("required_evidence", [])}
        evidence = []
        for item in result["evidence"]:
            requirement = expected_evidence.pop((item["kind"], item["id"]))
            data = base64.b64decode(item["content_b64"], validate=True)
            if (blob_digest(data) != item["sha256"] or len(data) != item["size_bytes"]
                    or item["media_type"] != requirement["media_type"]):
                raise ValueError("Invalid scoring evidence")
            evidence.append({key: value for key, value in item.items() if key != "content_b64"})
        if expected_evidence or wire_digest({**result, "evidence": evidence}) != expected:
            raise ValueError("Scoring result digest or evidence differs")

    def finish(self, job, request, root):
        write_json(root / "job.json", {**job, "state": "running"})
        try:
            feedback = self.dataset.grade(request["case_id"], request["result"], root)
            terminal = {**job, "state": "completed", "feedback": feedback}
        except Exception as exc:
            write_json(root / "diagnostic.json", {"error_type": type(exc).__name__, "error": str(exc)})
            terminal = {**job, "state": "failed", "problem": {"code": "grader_failed",
                        "message": "The original Benchmark grader failed", "retryable": True}}
        write_json(root / "job.json", terminal)
