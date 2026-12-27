"""Local scoring methods for normalized business results."""
from __future__ import annotations

import json

from rsi_platform.integrations.benchmarks.contracts import Case
from rsi_platform.integrations.benchmarks.graders import mock_rubric
from rsi_platform.protocols.json_output import parse_json_output
from rsi_platform.protocols.model import digest
from rsi_platform.protocols.validation import HEX, IDENTIFIER

JSON_METHODS = {"json_exact", "json_fields"}


def valid_expected(method: str, expected) -> bool:
    if method == "mock_rubric":
        return mock_rubric.valid_reference(expected)
    if method == "text_exact":
        return isinstance(expected, str)
    if method == "json_exact":
        return isinstance(expected, (dict, list))
    if method == "json_fields":
        return isinstance(expected, dict) and bool(expected)
    if not isinstance(expected, list) or not expected:
        return False
    ids = set()
    for rule in expected:
        if (not isinstance(rule, dict) or not {"artifact_id", "media_type"} <= rule.keys() <= {"artifact_id", "media_type", "sha256"}
                or not isinstance(rule["artifact_id"], str) or not IDENTIFIER.fullmatch(rule["artifact_id"])
                or rule["artifact_id"] in ids or not isinstance(rule["media_type"], str) or not rule["media_type"]
                or "sha256" in rule and (not isinstance(rule["sha256"], str) or not HEX.fullmatch(rule["sha256"]))):
            return False
        ids.add(rule["artifact_id"])
    return True


def exact_score(case: Case, output: str) -> float:
    if not isinstance(case.expected, str):
        raise ValueError("text_exact expects a string reference")
    return float(output.strip() == case.expected.strip())


def decode_json_output(case: Case, output: str, *, revision: str):
    if not isinstance(case.expected, (dict, list)):
        raise ValueError("JSON scoring expects an object or array reference")
    return parse_json_output(output, type(case.expected)) if revision == "2" else json.loads(output)


def score_case(case: Case, output: str, method: str, raw: dict | None = None, *,
               revision: str = "1") -> tuple[float, str]:
    if method == "mock_rubric":
        return mock_rubric.score(case.expected, output)
    if method == "text_exact":
        score = exact_score(case, output)
        return score, "Output matched the reference" if score else "Output did not match the reference"
    if method == "artifact_checks":
        if not isinstance(case.expected, list) or not case.expected:
            raise ValueError("artifact_checks expects a nonempty list of rules")
        attachments = (raw or {}).get("trace", {}).get("attachments", [])
        actual = {item["artifact_id"]: item for item in attachments}
        matched = sum(all(actual.get(rule["artifact_id"], {}).get(key) == wanted for key, wanted in rule.items())
                      for rule in case.expected)
        return matched / len(case.expected), f"{matched}/{len(case.expected)} artifacts matched"
    try:
        actual = decode_json_output(case, output, revision=revision)
        actual_digest = digest(actual)
    except (ValueError, TypeError):
        return 0.0, "Output is not an unambiguous finite JSON answer" if revision == "2" else "Output is not a finite JSON value"
    if method == "json_exact":
        score = float(actual_digest == digest(case.expected))
        return score, "JSON output matched the reference" if score else "JSON output did not match the reference"
    if method != "json_fields" or not isinstance(case.expected, dict) or not case.expected:
        raise ValueError("json_fields expects a nonempty object reference")
    matched = sum(isinstance(actual, dict) and key in actual and digest(actual[key]) == digest(wanted)
                  for key, wanted in case.expected.items())
    return matched / len(case.expected), f"{matched}/{len(case.expected)} JSON fields matched"
