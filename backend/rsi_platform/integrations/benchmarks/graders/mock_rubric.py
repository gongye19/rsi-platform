"""联调用评分替身。程序项验证输出，语义项只检查演示样例中的关键事实。"""

import json
import re


def fraction(rule, output):
    check = rule.get("check", {})
    if "values" in check:
        try:
            data = json.loads(output)
        except ValueError:
            return 0
        values = check["values"]
        return sum(isinstance(data, dict) and data.get(k) == v for k, v in values.items()) / len(values)
    if "file" in check:
        tag = re.escape(check["file"])
        return float(bool(re.search(rf"<{tag}\b.*?</{tag}>", output, re.I | re.S)))
    tokens = set(
        re.findall(
            r"[AB]0\d|\d+(?:\.\d+)?%?|等权|初始|低于|缺测|填零|虚线|复测|阈值|风险|mΩ", rule["criterion"]
        )
    )
    return sum(t in output for t in tokens) / len(tokens) if tokens else 0


def valid_reference(ref):
    required = {"task_id", "revision", "version_id", "rubric"}
    if not isinstance(ref, dict) or set(ref) not in (required, required | {"decision", "reviewed_at"}):
        return False
    if not isinstance(ref["task_id"], str) or not ref["task_id"]:
        return False
    if any(type(ref[k]) is not int or ref[k] <= 0 for k in ("revision", "version_id")):
        return False
    if not isinstance(ref["rubric"], list):
        return False
    for rule in ref["rubric"]:
        if (
            not isinstance(rule, dict)
            or rule.get("type") not in ("llm", "code")
            or not isinstance(rule.get("criterion"), str)
            or not rule["criterion"].strip()
            or type(rule.get("points")) not in (int, float)
            or rule["points"] <= 0
        ):
            return False
        check = rule.get("check")
        if rule["type"] == "code":
            if not isinstance(check, dict) or not (
                (set(check) == {"file"} and check["file"] in ("html", "svg"))
                or (set(check) == {"values"} and isinstance(check["values"], dict) and check["values"])
            ):
                return False
        elif "check" in rule:
            return False
    return sum(r["points"] for r in ref["rubric"]) == 10


def score(ref, output):
    value = sum(rule["points"] * fraction(rule, output) for rule in ref["rubric"]) / 10
    return round(value, 6), "模拟评分，按冻结规则检查结构化结果和关键词。"
