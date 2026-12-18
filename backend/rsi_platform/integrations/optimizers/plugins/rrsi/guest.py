"""Run upstream RRSI using platform trials and a bounded private worktree."""

import gzip
import json
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

sys.path.append(str(Path(__file__).parent))
from guest_wire import evaluate, export_file, request, run


COMPONENT_TAGS = {
    "skills": "skill", "agent_definitions": "subagent", "custom_tools": "client_tool",
    "instructions_rules": "prompt", "system_prompt": "prompt", "plugin_tool_system": "control_flow", "context_management": "context_mgmt", "execution_policy": "config",
}


class SearchBudgetExhausted(BaseException):
    pass


def install_reflection(llm, limit):
    model_calls = 0
    model_lock = Lock()

    def generate(prompt, system=None, max_retries=6, json_only=False, model=None, max_tokens=20000,
                 cache_prefix=None):
        nonlocal model_calls
        with model_lock:
            if model_calls >= limit:
                raise SearchBudgetExhausted("model_call_budget")
            model_calls += 1
        messages = []
        if system or json_only:
            messages.append({"role": "system", "content": (system or "") + (llm._JSON_SUFFIX if json_only else "")})
        messages.append({"role": "user", "content": "\n\n".join(part for part in (cache_prefix, prompt) if part)})
        result = request("chat", request={"messages": messages})
        reply = result["choices"][0]["message"]["content"]
        if not isinstance(reply, str) or not reply.strip():
            raise ValueError("RRSI worker returned no text")
        return llm.extract_json(reply) if json_only else reply

    llm.generate = generate


def bounded_workspace(workspace_type, targets):
    class Workspace(workspace_type):
        def edit(self, rel, old, new):
            path = self._safe(rel)
            name = path.relative_to(self.dir).as_posix()
            grant = targets.get(name)
            if not grant or not grant["writable"]:
                return f"ERROR: {name} is outside the edit plan"
            if not path.is_file():
                return f"ERROR: no such file {rel}"
            source = path.read_bytes().decode("utf-8")
            if not new and old == source:
                if not (grant["create"] or grant["delete"]):
                    return f"ERROR: deleting {name} is outside the edit plan"
                path.unlink()
                return f"OK: deleted {name}"
            # The upstream text-mode edit translates CRLF in untouched lines.
            if not old or source.count(old) != 1:
                return "ERROR: old string must match exactly once, including whitespace"
            path.write_bytes(source.replace(old, new, 1).encode("utf-8"))
            return f"OK: edited {rel}"

        def read(self, rel):
            path = self._safe(rel)
            return path.read_bytes().decode("utf-8") if path.is_file() else f"ERROR: no such file {rel}"

        def write(self, rel, content):
            name = self._safe(rel).relative_to(self.dir).as_posix()
            grant = targets.get(name)
            if not grant or not (grant["create"] or grant["delete"]):
                return f"ERROR: writing the whole file {name} is outside the edit plan; use edit_file on its content"
            return super().write(rel, content)

    return Workspace


def validate_snapshot(snapshot: dict, targets: dict, seed: dict) -> None:
    if snapshot.keys() - targets.keys():
        raise ValueError("Candidate adds undeclared paths")
    for name, target in targets.items():
        value = snapshot.get(name)
        if value == seed.get(name):
            continue
        if not target["writable"] or (value is None and not target["delete"]) or (
                value is not None and name not in seed and not target["create"]):
            raise ValueError(f"Candidate is outside the edit plan: {name}")
        if value is not None and ("\0" in value or len(value.encode()) > 65_536):
            raise ValueError(f"Invalid asset: {name}")
        if value is not None and target["selector"] and target["type"] != "str":
            if type(json.loads(value)).__name__ != target["type"]:
                raise ValueError(f"Invalid configuration field type: {name}")


def platform_domain(domain_type, task_result, config, smoke_tasks):
    tasks = {f"task-{index + 1:04d}": name for index, name in enumerate(config["train"])}
    targets = config["targets"]
    seed = config["seed_candidate"]
    train_calls = 0

    class PlatformDomain(domain_type):
        name = "platform"
        source_exts = {".txt", ".md", ".json", ".js", ".ts"}
        component_signals = [(COMPONENT_TAGS[target["component"]], [rf"{re.escape(name)}(?:\s|$)"])
                             for name, target in targets.items() if target["component"] in COMPONENT_TAGS]
        briefs = {
            "analyst": "Find reusable improvements using the measured task scores and business execution evidence.",
            "digester": "Ground findings in the recorded model, tool and business events.",
            "proposer": "Improve the selected native harness files and configuration fields together. "
                        "For a deletable file, use edit_file with its full contents and an empty replacement. "
                        "Do not encode task answers or modify the scorer, connection or business entry point.",
            "critic": "Reject task-specific shortcuts and edits that change grading or cross the experiment boundary.",
        }

        def constitution(self, root):
            return ("Frozen edit plan (config fields are projected separately).\n" + json.dumps(targets, indent=2),
                    "Choose one or more compatible components based on the trial evidence. "
                    "For a new Skill, infer its purpose from trial evidence. Use the reserved directory name as "
                    "the YAML name, provide a description of when to use it, then write the Markdown instructions. "
                    "Code modules must use the pinned OpenCode runtime and existing dependencies.")

        def evolve_ids(self):
            return list(tasks)

        def smoke_ids(self, incumbent_per_task=None):
            return self.evolve_ids()[:smoke_tasks]

        def read_snapshot(self, root):
            folder = self.harness_dir(root)
            return {p.relative_to(folder).as_posix(): p.read_bytes().decode("utf-8")
                    for p in sorted(folder.rglob("*")) if p.is_file()}

        def candidate(self, root):
            snapshot = self.read_snapshot(root)
            validate_snapshot(snapshot, targets, seed)
            return snapshot

        @staticmethod
        def trial_path(runs_dir, job, task, index):
            return runs_dir / "jobs" / job / f"{task}-{index}.json.gz"

        def run(self, root, runs_dir, job, ids, k, log_prefix=""):
            nonlocal train_calls
            snapshot = self.candidate(root)
            for index in range(k):
                pending = [task for task in ids if not self.trial_path(runs_dir, job, task, index).is_file()]
                for start in range(0, len(pending), 16):
                    batch = pending[start:start + 16]
                    if train_calls + len(batch) > config["max_train_calls"]:
                        raise SearchBudgetExhausted("trial_budget")
                    train_calls += len(batch)
                    rows = evaluate(snapshot, [tasks[task] for task in batch], transient=job.endswith("_smoke"))
                    for task, row in zip(batch, rows, strict=True):
                        if (row["case_id"] != tasks[task] or type(row["score"]) not in (int, float)
                                or not 0 <= row["score"] <= 1):
                            raise ValueError("RRSI received mismatched or invalid trial scores")
                        path = self.trial_path(runs_dir, job, task, index)
                        path.parent.mkdir(parents=True, exist_ok=True)
                        with gzip.open(path, "wt", encoding="utf-8") as stream:
                            json.dump(row, stream, ensure_ascii=False)

        def load_trial(self, runs_dir, job, task_id, trial):
            with gzip.open(self.trial_path(runs_dir, job, task_id, trial), "rt", encoding="utf-8") as stream:
                return json.load(stream)

        def score(self, runs_dir, job, ids, k):
            results = {}
            complete = True
            for task in ids:
                rows = [self.load_trial(runs_dir, job, task, index) for index in range(k)]
                tokens = [row.get("total_tokens") for row in rows]
                complete &= all(type(count) is int and count > 0 for count in tokens)
                results[task] = task_result([row["score"] for row in rows], tokens=tokens,
                                           missing=sum(row.get("failed", False) for row in rows))
            if not complete:
                # Upstream excludes absent token values when computing the mean.
                # Invalidate the whole measurement instead of selecting on partial costs.
                for outcome in results.values():
                    outcome.missing = k
            return results, {"complete_usage": complete}

        def smoke(self, root, runs_dir, job, ids):
            try:
                snapshot = self.candidate(root)
            except ValueError as error:
                return False, {"reason": str(error)}
            rejection = request("check_candidate", candidate=snapshot)
            if rejection:
                return False, {"reason": rejection}
            self.run(root, runs_dir, job, ids, 1)
            outcomes, details = self.score(runs_dir, job, ids, 1)
            return all(not result.missing for result in outcomes.values()), details

        def render_trace(self, rec, detail=False):
            return json.dumps(rec, ensure_ascii=False, indent=2)[:50_000]

        def task_row(self, task_id, rec, result):
            return f"{task_id}: score={result.mean:.4f}, last-run tokens={rec.get('total_tokens')}"

    return PlatformDomain()


def main(config, _source):
    from rrsi import gitops, llm
    from rrsi.config import RRSIConfig
    from rrsi.domain import Domain
    from rrsi.evaluate import TaskResult

    install_reflection(llm, config["max_model_calls"])
    # These upstream modules bind generate at import time.
    from rrsi import propose
    from rrsi.loop import Run

    propose.Workspace = bounded_workspace(propose.Workspace, config["targets"])
    params = config["parameters"].copy()
    smoke_tasks = params.pop("smoke_tasks")
    domain = platform_domain(Domain, TaskResult, config, smoke_tasks)
    with TemporaryDirectory(prefix="rrsi-", dir="/tmp") as workspace:
        root = Path(workspace)
        folder = domain.harness_dir(root)
        folder.mkdir(parents=True)
        for name, value in config["seed_candidate"].items():
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value.encode("utf-8"))
        gitops.git(root, "init", "-q", check=True)
        gitops.commit_path(root, folder.relative_to(root), "Seed platform Harness")
        search = Run(domain, RRSIConfig(**params), root, root / "runs")
        try:
            baseline = search.baseline()
        except SystemExit as error:
            if search.eval_path("base").is_file():
                result = json.loads(search.eval_path("base").read_text())
                if not result["extra"]["complete_usage"]:
                    raise ValueError("RRSI needs complete target Agent token usage for every baseline trial") from error
            raise
        if params["delta"] is None:
            search.calibrate([baseline.job])
        for index in range(params["T"]):
            try:
                search.round(index)
            except SearchBudgetExhausted as stop:
                reason = str(stop)
                search.save_frontier({**search.frontier(), "stop_reason": reason})
                search.history.append({"t": index, "outcome": "STOPPED", "reason": reason, "accepted": False})
                break
        export_file(config, "frontier", search.frontier_path)
        export_file(config, "edit-history", search.runs / "history.jsonl")
        return domain.candidate(search.checkout("selected", search.branch))


if __name__ == "__main__":
    run(main)
