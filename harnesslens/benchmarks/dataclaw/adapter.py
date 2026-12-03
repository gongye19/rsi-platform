"""Native OpenCode adapter for the fixed 81/35 DataClaw split."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from harnesslens.benchmarks.adapters import BusinessBenchmark, BusinessLimits, runtime_sources, sha
from harnesslens.benchmarks.fdabench.adapter import cached_sha
from harnesslens.core.artifacts import write_json
from harnesslens.core.model_config import connection, generation_options
from .prepare import ASSETS
from .scorer import grade_answer


CONTRACT = """Use the local data snapshot only:
python source/dataclaw.py tables
python source/dataclaw.py sql 'SELECT ...'
python source/dataclaw.py search 'exact title or keyword'
python source/dataclaw.py company 'Chinese name or distinctive Pinyin prefix'
Use company_profile for the enterprise ledger. Use the fact tables and local
internal_metrics / policy_resource for business rules and source text.
The database preserves source values as text. Inspect names, units and years;
cast numbers for arithmetic and preserve any requested rounding.
Submission contract v3 (public, independent of reference answers):
Write only the machine answer to output/answer.txt. Put optional reasoning, calculations,
units and citations in output/explanation.md, never in answer.txt.
Choose the requested answer type from the question:
- Numeric: one signed decimal/scientific number, without units, percent signs, commas,
  equations or prose. For a percentage requested as a number, write its numeric percentage
  value without %. Preserve the requested rounding and signed subtraction order.
- Yes/no: exactly Yes or No. Equality/tie: exactly Equal. These are the submission labels
  for both English and Chinese questions. Do not append reasons or parentheses.
- Entity/category: the entity label only, in the question's language; reuse the entity
  wording from the question when present. Do not add articles, a sentence or explanatory
  suffixes that are not part of the entity's name.
Comparison-label namespace (serialization only; determine the winner from evidence):
- If asked WHICH side is higher/lower, return the winning entity label, NOT the winning
  quantity/metric phrase. For two companies use the full winning company name exactly as
  named in the question, without words such as "the total number ... of".
- For a company versus an industry median/maximum/minimum/benchmark, the allowed unequal
  labels are the company's full name or the literal label industry (the benchmark side).
  Return Equal for a tie. Do not write the metric name or the full comparison option.
- For industry-versus-industry comparisons, use only the winning category name in the
  question's language. English category labels omit a grammatical leading "the" and the
  generic trailing word "industry" or "sector". Preserve the rest of the category name.
- These rules apply to WHICH-side answers, not yes/no or numeric-difference questions.
Do not guess missing facts or treat NULL as zero without a visible business rule. If reliable
evidence is missing, state that limitation. Do not use the web.
The final chat may explain the result; only answer.txt is the machine submission when present."""


def verify_assets(data_root, split_path):
    receipt_path = data_root / "verified-assets.json"
    if not receipt_path.is_file():
        raise ValueError("Prepare DataClaw assets first with scripts/prepare_dataclaw.py")
    receipt = json.loads(receipt_path.read_text())
    if receipt.get("split_sha256") != sha(split_path) or set(receipt.get("sha256", {})) != set(ASSETS):
        raise ValueError("DataClaw assets do not match the pinned split")
    for name in ASSETS:
        path = data_root / name
        if not path.is_file() or cached_sha(path) != receipt["sha256"][name]:
            raise ValueError(f"DataClaw asset missing or changed: {name}")
    return receipt


def _model_fingerprint(role):
    selected = connection(role)
    options = generation_options(role, api=selected["api"])
    return {**{name: selected[name] for name in ("model", "base_url", "api")},
            **({"generation": options} if options else {})}


class DataClawAdapter(BusinessBenchmark):
    cell = "dataclaw"

    def __init__(self, repo_root):
        self.repo_root = Path(repo_root).resolve()
        self.data_root = Path(os.environ.get(
            "HAI_DATACLAW_ROOT", self.repo_root / "benchmarks/dataclaw/data"
        )).expanduser().resolve()
        self.split_path = self.repo_root / "configs/dataclaw_split.json"

    @property
    def max_concurrency(self):
        return int(os.environ.get("HAI_MAX_ROLLOUT_CONCURRENCY", "4"))

    def limits(self):
        return BusinessLimits(timeout_s=float(os.environ.get("HAI_CRM_TIMEOUT_S", "900")))

    def target_model(self):
        return connection("execution")["model"]

    def split(self):
        from harnesslens.benchmarks.benchmark_splits import load_benchmark_split

        return load_benchmark_split(self.cell)

    def benchmark_config(self):
        from harnesslens.benchmarks.cell_config import benchmark_config

        return benchmark_config(self.repo_root, self.cell)

    def _rows(self, name):
        with (self.data_root / name).open(encoding="utf-8") as stream:
            return {row["task_id"]: row for row in map(json.loads, stream)}

    def public_task(self, task_id):
        row = self._rows("tasks.jsonl")[task_id]
        return {"task_id": task_id, "question": row["question"]}

    def explorer_input(self, task_ids):
        if set(task_ids) - set(self.split().train):
            raise ValueError("Explorer may only receive TRAIN tasks")
        return {"benchmark_kind": self.cell, "cell": self.cell,
                "tasks": [self.public_task(task_id) for task_id in task_ids],
                "environment": {"tool_transport": {"kind": "cli", "contract": CONTRACT},
                                "runtime_contract": self.loading_contract()},
                "forbidden_inputs": ["reference answers", "host grader", "TEST tasks"]}

    def prepare_task(self, workspace, task_id, resources):
        source = Path(workspace) / "source"
        source.mkdir()
        (Path(workspace) / "output").mkdir()
        task = self.public_task(task_id)
        write_json(source / "task.json", task)
        shutil.copyfile(Path(__file__).with_name("client.py"), source / "dataclaw.py")
        shutil.copyfile(self.data_root / "companies.json", source / "companies.json")
        # Give each sandbox its own inode. Clone on filesystems that support
        # copy-on-write, leaving the host snapshot outside the write boundary.
        database = self.data_root / "database.duckdb"
        target = source / database.name
        copy_flag = "-c" if sys.platform == "darwin" else "--reflink=auto"
        cp = shutil.which("cp")
        if not cp or subprocess.run([cp, copy_flag, str(database), str(target)],
                                    capture_output=True, check=False).returncode:
            shutil.copyfile(database, target)
        return {"prompt": task["question"] + "\n\n" + CONTRACT}

    def grade(self, task_id, answer):
        reference = self._rows("references.jsonl")[task_id]["answer"]
        return {"reward": grade_answer(reference, answer),
                "validator_sha256": sha(Path(__file__).with_name("scorer.py"))}

    def source_files(self):
        return [*Path(__file__).parent.glob("*.py"), self.split_path,
                self.repo_root / "harnesslens/evaluation/native_benchmark.py",
                self.repo_root / "harnesslens/benchmarks/crm_eval.py",
                self.repo_root / "harnesslens/harnesses/opencode_runtime.py",
                self.repo_root / "harnesslens/harnesses/native_harness_driver.py",
                self.repo_root / "harnesslens/infrastructure/process_isolation.py",
                self.repo_root / "harnesslens/infrastructure/loopback_gateway.py",
                self.repo_root / "harnesslens/infrastructure/chat_completions_proxy.py",
                self.repo_root / "harnesslens/infrastructure/provider_account.py",
                *map(Path, runtime_sources())]

    def fingerprint(self):
        import duckdb
        from harnesslens.core.config import resolve_opencode_binary, opencode_version
        from harnesslens.harnesses.business_agent import load_config
        from harnesslens.harnesses.component_policy import policy_contract

        if load_config():
            raise ValueError("This DataClaw adapter uses the native OpenCode runner")
        binary = resolve_opencode_binary()
        return {"benchmark": self.cell, "assets": verify_assets(self.data_root, self.split_path),
                "split": self.split().fingerprint(),
                "models": {role: _model_fingerprint(role) for role in ("execution", "analysis")},
                "binary": cached_sha(binary), "opencode_version": opencode_version(binary),
                "duckdb_version": duckdb.__version__,
                "component_policy": policy_contract(),
                "source": {str(path.relative_to(self.repo_root)): sha(path) for path in self.source_files()}}

    def baseline_fields(self, harness):
        if harness != "opencode":
            raise ValueError("DataClaw uses native OpenCode")
        return {"target_model": self.target_model(), "user_model": None,
                "benchmark_environment": self.fingerprint(), "rollout": self.limits().to_dict()}

    def run_batch(self, **kwargs):
        from harnesslens.evaluation.native_benchmark import run_batch

        return run_batch(adapter=self, **kwargs)
