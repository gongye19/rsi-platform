"""Benchmark original published NMC claims against a public measurement corpus."""
from __future__ import annotations

import csv
import hashlib
import json
import re
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from rsi_platform.infrastructure.files import write_json
from rsi_platform.integrations.harnesses.selectors import split_skill_document
from rsi_platform.protocols.model import canonical, digest

from service import HERE, RULE, ResearchBusiness, saw_model_text

DATASET = "GenData-Research/scientific-verification"
REVISION = "339f1b02e2c518998d49b53c69c29337f4dffec5"
SOURCE_HASHES = {
    "cases_dev.csv": "406796c01a41bc03b2ca0111fd87b5f399d9305563a2cb3621fc3e7ba1d10886",
    "piles.csv": "a08a7507765cf51068704dce7d87c4a9ffe9e0080f97d10c7bd36e7423e930ec",
    "records.csv": "66f5225278c5dab6d5dbb2efba347fee6d37026518288c095eeff943ec0f95e9",
}
BENCHMARK_ID = "nmc-claims-retrieval"
VERSION = f"train-val50-json2-{REVISION[:12]}"
BASE = "Use battery_lookup to check the scientific claim against the published measurements and return the requested verdict."
AGENT_NAME = "nmc-verifier"
AGENT_FILE = "project/opencode.json"
SKILLS = {
    "nmc-evidence": ("Check a battery claim against retrieved measurement evidence.",
                     "Compare the requested test conditions with the retrieved measurement before choosing a verdict.\n"),
    "nmc-search": ("Plan how to retrieve useful battery measurement records.", ""),
    "nmc-verdict": ("Review the evidence and decide which verdict it supports.", ""),
}
GROUPS = {
    "train": ("v5-P1", "v5-P2", "v5-P3", "v5-P4", "v6-P2", "v6-P3", "v6-P4"),
    "val": ("v6-P1", "v6-P5", "v6-P6", "v6-P7"),
}
CLASSES = {"supported", "not_supported", "no_comparable_evidence"}
STOP_WORDS = set(("capacity cycle cycles material cell only after at under the that for with from and a an to "
                  "reaches retention reported measured study evidence more least nmc test charge discharge mah g "
                  "equal than of by as in on before li ni co mn o").split())
RECORD_FIELDS = ("record_id", "doi", "material", "canonical_material_id", "sentence", "value_mAh_g",
                 "capacity_type", "capacity_qualifier", "cycle_context", "cycle_n", "c_rate", "voltage_window_lower_V",
                 "voltage_window_upper_V", "voltage_reference", "voltage_upper_vs_Li_V", "cell_type", "counter_electrode",
                 "operating_temperature_C", "operating_temperature_raw", "electrolyte", "electrolyte_solvent",
                 "electrolyte_additive", "electrolyte_composition_raw", "modifier")


def read_rows(path):
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def skill_path(name):
    return f"skills/{name}/SKILL.md"


def gepa_harness():
    files = {RULE: BASE, AGENT_FILE: json.dumps({
        "agent": {AGENT_NAME: {"prompt": "You verify scientific claims about NMC cathodes using published measurements."}},
    }, indent=2) + "\n"}
    resources = [
        {"component": "instructions_rules", "path": RULE, "selector": []},
        {"component": "system_prompt", "path": AGENT_FILE, "selector": ["agent", AGENT_NAME, "prompt"]},
    ]
    for name, (description, body) in SKILLS.items():
        path = skill_path(name)
        files[path] = f"---\nname: {name}\ndescription: {description}\n---\n{body}"
        resources.append({"component": "skills", "path": path, "selector": []})
    return files, resources


def write_packages(source: Path, root: Path, *, groups=None, version=None):
    groups = GROUPS if groups is None else groups
    version = VERSION if version is None else version
    for name, expected in SOURCE_HASHES.items():
        with (source / name).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise ValueError(f"{name} does not match the pinned NMC dataset revision {REVISION}")
    rows = read_rows(source / "cases_dev.csv")
    cases = {split: [{"id": row["case_id"], "split": split,
                      "public": {"question": row["claim"], "paper_set": row["prompt_id"].split("-", 1)[0]},
                      "expected": {"answer": row["correct_verdict"]}}
                     for row in rows if row["prompt_id"] in prompt_groups]
             for split, prompt_groups in groups.items()}
    ids = [case["id"] for group in cases.values() for case in group]
    if len(rows) != 50 or len(ids) != 50 or len(set(ids)) != 50 or any(
            {case["expected"]["answer"] for case in group} != CLASSES for group in cases.values()):
        raise ValueError("Expected 50 distinct NMC claims and coverage of all three verdicts in every split")
    package = root / "benchmark"
    package.mkdir()
    context = {"source": DATASET, "revision": REVISION, "prompt_groups": groups}
    write_json(package / "benchmark.json", {"format": "rsi.benchmark.v2", "benchmark_id": BENCHMARK_ID,
               "version": version, "splits": {"train": "train.jsonl", "val": "val.jsonl"},
               "grading": {"method": "json_fields"}, "context": context})
    for split, items in cases.items():
        (package / f"{split}.jsonl").write_bytes(b"".join(canonical(row) + b"\n" for row in items))
    return {split: len(items) for split, items in cases.items()}


def search_query(text):
    words = tuple(dict.fromkeys(word for word in re.findall(r"[a-z0-9]+", text.lower()) if word not in STOP_WORDS))
    return " OR ".join(f'"{word}"' for word in words[:60]) or '"nmc"'


class NMCLiteratureBusiness(ResearchBusiness):
    tool_file = HERE / "nmc_lookup.ts"
    gateway_timeout = 75
    agent_timeout = 150
    model_output_limit = 6144

    def __init__(self, *args, source, expanded_harness=False, **kwargs):
        self.source = source
        self.expanded_harness = expanded_harness
        if expanded_harness:
            self.harness_files = frozenset({RULE, AGENT_FILE, *(skill_path(name) for name in SKILLS)})
        super().__init__(*args, **kwargs)

    def active_skills(self, native):
        bodies = {}
        if self.expanded_harness:
            for name in SKILLS:
                path = skill_path(name)
                _, body = split_skill_document(path, (native / path).read_text())
                if body.strip():
                    bodies[name] = body.strip()
        return bodies

    def configure_harness(self, native, config_dir):
        if not self.expanded_harness:
            return super().configure_harness(native, config_dir)
        prompt = json.loads((native / AGENT_FILE).read_bytes())["agent"][AGENT_NAME]["prompt"]
        config = {"agent": {AGENT_NAME: {"prompt": prompt, "mode": "primary", "steps": 10}}}
        for name in self.active_skills(native):
            target = config_dir / skill_path(name)
            target.parent.mkdir(parents=True)
            shutil.copyfile(native / skill_path(name), target)
        if (config_dir / "skills").is_dir():
            config["skills"] = {"paths": [str(config_dir / "skills")]}
            config["permission"] = {"*": "deny", "battery_lookup": "allow", "skill": "allow"}
        return config, ["--agent", AGENT_NAME]

    def task_prompt(self, question, native):
        prompt = super().task_prompt(question, native)
        skills = self.active_skills(native)
        if skills:
            prompt = f"Load each of these skills with the skill tool before answering: {', '.join(skills)}.\n\n{prompt}"
        return prompt

    def verify_harness_activation(self, native, session, calls):
        super().verify_harness_activation(native, session, calls)
        if self.expanded_harness:
            prompt = json.loads((native / AGENT_FILE).read_bytes())["agent"][AGENT_NAME]["prompt"]
            if not saw_model_text(calls, session, {"system", "developer"}, prompt.strip()):
                raise ValueError("The candidate named Agent prompt was not observed at the model boundary")
            for name, body in self.active_skills(native).items():
                if not saw_model_text(calls, session, {"tool"}, body):
                    raise ValueError(f"The candidate Skill {name} was not observed at the model boundary")

    def make_database(self, root):
        files = {name: self.source / name for name in ("records.csv", "piles.csv")}
        revision = digest({
            "source": {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in files.items()},
            "lookup": hashlib.sha256(self.tool_file.read_bytes()).hexdigest(), "fields": RECORD_FIELDS,
        })
        papers = read_rows(files["piles.csv"])
        records = read_rows(files["records.csv"])
        path = root / "literature.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE collections (name TEXT, doi TEXT, PRIMARY KEY (name, doi));
                CREATE TABLE measurements (id TEXT PRIMARY KEY, doi TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE VIRTUAL TABLE measurement_fts USING fts5(record_id UNINDEXED, keywords);
            """)
            db.executemany("INSERT OR IGNORE INTO collections VALUES (?, ?)", ((r["run"], r["doi"].lower()) for r in papers))
            for record in records:
                essential = {field: record[field].strip() for field in RECORD_FIELDS if record[field].strip()}
                db.execute("INSERT INTO measurements VALUES (?, ?, ?)",
                           (record["record_id"], record["doi"].lower(), canonical(essential).decode()))
                db.execute("INSERT INTO measurement_fts VALUES (?, ?)", (record["record_id"], " ".join(essential.values())))
        return path, revision, frozenset(row["run"] for row in papers)

    def prepare(self, task, workspace):
        claim = " ".join(task["question"].split())
        paper_set = task["paper_set"]
        if paper_set not in self.corpus:
            raise ValueError("Unknown collection for this NMC claim")
        write_json(workspace / "research-context.json", {"database": str(self.database), "topic": paper_set,
                   "claim": claim, "query": search_query(claim), "database_revision": self.database_revision})
        return claim, paper_set

    def prompt(self, claim):
        return (
            f"Published NMC cathode claim: {claim}\n"
            "Call battery_lookup to inspect the published measurements. Based on the returned evidence, classify the "
            "claim as supported, not_supported, or no_comparable_evidence. Return one JSON object with answer "
            "(one of those three labels exactly) and citations (an array of DOI strings)."
        )

    def verify(self, reply, evidence):
        dois = {row["doi"].casefold() for item in evidence for row in item.get("records", [])}
        citations = reply["citations"]
        return reply["answer"] in CLASSES and bool(citations) and all(doi.casefold() in dois for doi in citations)

    def parse_reply(self, text):
        try:
            return super().parse_reply(text)
        except ValueError:
            return {"answer": "", "citations": [], "malformed_response": True}

    def failed_reply(self, errors):
        if len(errors) == 1:
            message = errors[0].get("data", {}).get("message", "")
            if (message.startswith("The user has specified a rule which prevents you from using this specific tool call.")
                    and re.search(r'"permission"\s*:\s*"doom_loop"', message)):
                return {"answer": "", "citations": [], "agent_failure": "tool_call_rejected"}
        return super().failed_reply(errors)
