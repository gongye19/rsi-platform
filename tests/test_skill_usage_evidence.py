import json

import pytest

from harnesslens.evolution.experience import compact_channel_usage
from harnesslens.evolution.analyzer import _rollout_channel_usage


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("serialized", [False, True])
def test_native_skill_calls_survive_argument_formats_and_duplicate_messages(nested, serialized):
    # Shape retained by native FDA trials; no precomputed skills_invoked field.
    args = {"name": "verify-aggregate-grain"}
    function = {"name": "skill", "arguments": json.dumps(args) if serialized else args}
    call = {"id": "call-real", **({"function": function} if nested else function)}
    message = {"role": "assistant", "tool_calls": [call]}
    raw = {"messages": [message, message], "model_context": {"skills_available": [{"name": args["name"]}]}}
    usage = compact_channel_usage(raw)
    assert usage["skills_invoked"] == [{"name": args["name"], "n_calls": 1}]
    raw["messages"].append({"role": "assistant", "tool_calls": [{**call, "id": "call-second"}]})
    assert compact_channel_usage(raw)["skills_invoked"][0]["n_calls"] == 2


def test_missing_and_malformed_evidence_are_not_observed_zero():
    assert compact_channel_usage({})["skills_invocation_evidence"] == "unavailable"
    assert compact_channel_usage({"messages": []})["skills_invocation_evidence"] == "unavailable"
    assert "skills_invocation_evidence" not in compact_channel_usage({"messages": [{"role": "assistant", "content": "No tool needed"}]})
    malformed = {"messages": [{"tool_calls": [{"name": "skill", "arguments": "{broken"}]}]}
    assert compact_channel_usage(malformed)["skills_invocation_evidence"] == "unavailable"


def test_analyzer_receives_unknown_instead_of_a_fabricated_zero(tmp_path):
    trial = tmp_path / "trial.jsonl"
    trial.write_text(json.dumps({"trial": 0, "model_context": {"skills_available": [{"name": "route"}]}}))
    rollout = tmp_path / "rollout.json"
    rollout.write_text(json.dumps({"per_task": {"question": {"trajectory_paths": [str(trial)]}}}))
    decision = {"candidate": {"workspace_delta": {"files": [{"path": ".opencode/skills/route/SKILL.md"}]}}}
    item = _rollout_channel_usage(rollout, decision)[0]["on_demand"][0]
    assert item["available"] is True
    assert item["invocations"] is None
