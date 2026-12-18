"""Adapter executed inside the isolated container alongside unmodified GEPA."""

import contextlib
import json
import sys
import tarfile
from pathlib import Path


def reflection_example(row, name, new_skills):
    feedback = {"grade": row["score"], "reason": row["reason"],
                "trace": row.get("component_trace", {}).get(name, row["trace"])}
    if name in new_skills:
        purpose = new_skills[name] or ("Infer a reusable skill from the trial evidence. Begin with one short line "
                                       "describing when to use it, followed by actionable steps.")
        feedback["new_skill"] = (f"{name}: {purpose} Write only the Markdown body. "
                                 "The platform adds YAML frontmatter.")
    return {"Inputs": row["input"], "Generated Outputs": row["output"], "Feedback": feedback}


def main():
    sys.path.append(str(Path(__file__).parent))
    from guest_wire import evaluate, notify, request

    with tarfile.open("/author.tar.gz") as archive:
        members = (member for member in archive if "/src/gepa/" in member.name)
        archive.extractall("/tmp/source", members=members, filter="data")
    source, = Path("/tmp/source").iterdir()
    sys.path.insert(0, str(source / "src"))
    from gepa import optimize
    from gepa.core.adapter import EvaluationBatch, GEPAAdapter

    class RemoteAdapter(GEPAAdapter):
        def evaluate(self, batch, candidate, capture_traces=False):
            rows = evaluate(candidate, batch, capture_traces=capture_traces)
            return EvaluationBatch(
                outputs=[row["output"] for row in rows], scores=[row["score"] for row in rows],
                trajectories=rows if capture_traces else None,
            )

        def make_reflective_dataset(self, candidate, eval_batch, components_to_update):
            if eval_batch.trajectories is None:
                raise ValueError("GEPA reflection requires recorded trajectories")
            return {name: [reflection_example(row, name, config.get("new_skills", {}))
                           for row in eval_batch.trajectories] for name in components_to_update}

    config = json.loads(sys.stdin.readline())
    reflection_calls = 0

    def reflect(prompt):
        nonlocal reflection_calls
        reflection_calls += 1
        return request("reflect", prompt=prompt)

    result = optimize(
        config["seed_candidate"], config["train"], valset=config["val"], adapter=RemoteAdapter(),
        reflection_lm=reflect, max_metric_calls=config["metric_budget"],
        stop_callbacks=lambda gepa_state: reflection_calls >= config["max_proposals"], **config["parameters"],
    )
    notify("selected", candidate=result.best_candidate)


if __name__ == "__main__":
    with contextlib.redirect_stdout(sys.stderr):
        main()
