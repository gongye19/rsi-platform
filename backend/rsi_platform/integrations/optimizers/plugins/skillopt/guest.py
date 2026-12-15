"""Run the author SkillOpt trainer against the platform's HTTP business tasks."""

import json
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent))
from guest_wire import chat_endpoint, conversation, evaluate, export_file, run


def train(start, source):
    from skillopt.config import flatten_config, load_config
    from skillopt.datasets.base import SplitDataLoader
    from skillopt.engine.trainer import ReflACTTrainer
    from skillopt.envs.base import EnvAdapter
    from skillopt.gradient.reflect import task_output_segment

    slot, = start["seed_candidate"]
    root = Path("/tmp/skillopt-run")
    seed = root / "seed.md"
    for split, ids in {"train": start["train"], "val": start["val"], "test": []}.items():
        folder = root / "splits" / split
        folder.mkdir(parents=True)
        (folder / "cases.json").write_text(json.dumps([{"id": key, "task_type": "business"} for key in ids]))
    seed.write_text(start["seed_candidate"][slot], encoding="utf-8")

    class RemoteEnvironment(EnvAdapter):
        def setup(self, cfg):
            super().setup(cfg)
            self.loader = SplitDataLoader(split_mode="split_dir", split_dir=str(root / "splits"))
            self.loader.setup(cfg)
            for key in ("analyst_workers", "failure_only", "minibatch_size", "edit_budget"):
                setattr(self, key, cfg[key])

        def get_dataloader(self):
            return self.loader

        def build_env_from_batch(self, batch, **kwargs):
            return batch.payload

        def build_train_env(self, batch_size, seed, **kwargs):
            return self.loader.build_train_batch(batch_size, seed, **kwargs).payload

        def build_eval_env(self, env_num, split, seed, **kwargs):
            return self.loader.build_eval_batch(env_num, split, seed, **kwargs).payload

        def rollout(self, items, skill_content, out_dir, **kwargs):
            results = []
            rows = evaluate({slot: skill_content}, [item["id"] for item in items])
            for row in rows:
                case_id = row["case_id"]
                folder = Path(out_dir) / "predictions" / task_output_segment(case_id, map_unsafe=True)
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "conversation.json").write_text(json.dumps(conversation(row), ensure_ascii=False))
                results.append({"id": case_id, "task_type": "business", "hard": int(row["score"] == 1),
                                "soft": row["score"], "task_description": json.dumps(row["input"], ensure_ascii=False),
                                "fail_reason": row["reason"] if row["score"] < 1 else ""})
            return results

        def get_task_types(self):
            return ["business"]

    cfg = flatten_config(load_config(str(source / "configs" / "_base_" / "default.yaml")))
    cfg.update(out_root=str(root / "run"), skill_init=str(seed), env="rsi_http", analyst_workers=1,
               eval_test=False, sel_env_num=len(start["val"]), optimizer_backend="openai_compatible",
               target_backend="openai_compatible", optimizer_model="rsi-broker", target_model="rsi-business",
               use_slow_update=False, use_meta_skill=False, gate_metric="soft", **start["parameters"])
    with chat_endpoint() as endpoint:
        cfg["openai_compatible_base_url"] = endpoint
        ReflACTTrainer(cfg, RemoteEnvironment()).train()
    selected = root / "run" / "best_skill.md"
    export_file(start, "best-skill", selected)
    return {slot: selected.read_text(encoding="utf-8")}


if __name__ == "__main__":
    run(train)
