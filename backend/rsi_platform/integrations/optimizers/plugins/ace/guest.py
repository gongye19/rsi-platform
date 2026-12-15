"""Run ACE's offline loop, with the remote business as its external Generator."""

import json
import os
import sys
from pathlib import Path
from statistics import mean

sys.path.append(str(Path(__file__).parent))
from guest_wire import chat_endpoint, evaluate, run


def train(start, _source):
    from ace.ace import ACE
    from ace.core.bulletpoint_analyzer import parse_playbook_line
    from openai import OpenAI

    slot, = start["seed_candidate"]
    root = Path("/tmp/ace-run")
    root.mkdir()
    os.chdir(root)

    class DataProcessor:
        def answer_is_correct(self, predicted, target):
            return json.loads(predicted)["score"] == 1

        def evaluate_accuracy(self, predictions, targets):
            return mean(self.answer_is_correct(answer, target) for answer, target in zip(predictions, targets, strict=True))

    class RemoteGenerator:
        model = "rsi-business"

        def generate(self, *, question, playbook, context, reflection, **kwargs):
            case_id = json.loads(context)["case_id"]
            transient = reflection != "(empty)"
            text = playbook + f"\n\n## Reflection for this attempt\n{reflection}\n" if transient else playbook
            row, = evaluate({slot: text}, [case_id], transient=transient)
            allowed_bullets = {bullet["id"] for line in playbook.splitlines() if (bullet := parse_playbook_line(line))}
            bullet_ids = []
            for event in row["trace"]:
                if event["event_type"] == "ace.bullets_used":
                    for bullet_id in event["data"].get("bullet_ids", []):
                        if isinstance(bullet_id, str) and bullet_id in allowed_bullets:
                            if bullet_id not in bullet_ids:
                                bullet_ids.append(bullet_id)
            final_answer = json.dumps({"output": row["output"], "score": row["score"]}, ensure_ascii=False)
            response = json.dumps({"final_answer": final_answer, "feedback": row["reason"], "trace": row["trace"]},
                                  ensure_ascii=False)
            return response, bullet_ids, {"output": row["output"], "trace_digest": row["trace_digest"]}

    def sample(key):
        task = start["case_inputs"][key]
        return {"question": task.get("question") or json.dumps(task, ensure_ascii=False),
                "context": json.dumps({"case_id": key, "task": task}, ensure_ascii=False),
                "target": start["train_references"].get(key, "")}

    playbook = start["seed_candidate"][slot]
    bullet_numbers = []
    for line in playbook.splitlines():
        bullet = parse_playbook_line(line)
        if bullet is not None:
            suffix = bullet["id"].rpartition("-")[2]
            if suffix.isascii() and suffix.isdecimal():
                bullet_numbers.append(int(suffix))
    with chat_endpoint() as endpoint:
        # The author SDK constructs its own agents; only the external I/O is bound here.
        os.environ["OPENAI_API_KEY"] = "offline-broker"
        ace = ACE(api_provider="openai", generator_model="rsi-business", reflector_model="rsi-reflector",
                  curator_model="rsi-curator", initial_playbook=playbook)
        ace.next_global_id = max(bullet_numbers, default=0) + 1
        client = OpenAI(api_key="offline-broker", base_url=endpoint, max_retries=0)
        ace.reflector.api_client = client
        ace.curator.api_client = client
        ace.generator = RemoteGenerator()
        ace.run(mode="offline", train_samples=[sample(key) for key in start["train"]],
                val_samples=[sample(key) for key in start["val"]], data_processor=DataProcessor(),
                config={"save_dir": str(root), "task_name": "rsi_http", "test_workers": 1,
                        "eval_steps": len(start["train"]), "api_provider": "openai", **start["parameters"]})
    return {slot: ace.best_playbook}


if __name__ == "__main__":
    run(train)
