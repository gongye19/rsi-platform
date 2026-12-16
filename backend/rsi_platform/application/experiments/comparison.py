"""Compare repeated grades against the frozen baseline."""
from collections.abc import Sequence
from decimal import Decimal
from statistics import mean

from rsi_platform.application.experiments.context import ValidationPolicy


def compare_case(baseline: Sequence[dict], candidate: Sequence[dict], *,
                 repeats: int, minimum_correct_delta: int | None = None,
                 trial_score_delta: float | None = None) -> dict:
    if len(baseline) != repeats or len(candidate) != repeats:
        raise ValueError("Validation comparison requires a complete set of repetitions for both versions")
    before = [row["score"] for row in baseline]
    after = [row["score"] for row in candidate]
    if trial_score_delta is not None:
        if any(type(score) not in (int, float) or not 0 <= score <= 1 for score in before + after):
            raise ValueError("Continuous validation requires scores between 0 and 1")
        # Match ordered scores so the comparison does not depend on trial arrival order.
        # Interpret the score and threshold as decimal values before subtracting.
        threshold = Decimal(str(trial_score_delta))
        differences = [Decimal(str(new)) - Decimal(str(old))
                       for old, new in zip(sorted(before), sorted(after), strict=True)]
        higher = sum(delta >= threshold for delta in differences)
        lower = sum(delta <= -threshold for delta in differences)
        minimum = repeats // 2 + 1
        net = higher - lower
        score = int(net >= minimum) - int(net <= -minimum)
        return {"baseline_mean": mean(before), "candidate_mean": mean(after),
                "higher_repetitions": higher, "lower_repetitions": lower, "score": score}
    if minimum_correct_delta is None:
        raise ValueError("Set a correct-count threshold for binary validation")
    if any(type(score) not in (int, float) or score not in (0, 1) for score in before + after):
        raise ValueError("Binary validation requires scores of 0 or 1")
    baseline_correct, candidate_correct = int(sum(before)), int(sum(after))
    delta = candidate_correct - baseline_correct
    score = int(delta >= minimum_correct_delta) - int(delta <= -minimum_correct_delta)
    return {"baseline_correct": baseline_correct, "candidate_correct": candidate_correct,
            "correct_delta": delta, "score": score}


def compare_validation(baseline: Sequence[dict], candidate: Sequence[dict], *,
                       repeats: int, minimum_correct_delta: int | None = None,
                       trial_score_delta: float | None = None) -> dict:
    cases = []
    for before, after in zip(baseline, candidate, strict=True):
        if before["case_id"] != after["case_id"]:
            raise ValueError("Validation must compare the same cases")
        change = compare_case(before["repetitions"], after["repetitions"],
                              repeats=repeats, minimum_correct_delta=minimum_correct_delta,
                              trial_score_delta=trial_score_delta)
        cases.append({"case_id": before["case_id"], **change})
    improved = [row["case_id"] for row in cases if row["score"] > 0]
    regressed = [row["case_id"] for row in cases if row["score"] < 0]
    score = len(improved) - len(regressed)
    policy = ({"minimum_trial_score_delta": trial_score_delta, "minimum_repetition_delta": repeats // 2 + 1}
              if trial_score_delta is not None else {"minimum_correct_delta": minimum_correct_delta})
    return {**policy, "repeats": repeats,
            "score": score, "accepted": score > 0,
            "improved": improved, "regressed": regressed,
            "unchanged": [row["case_id"] for row in cases if row["score"] == 0], "cases": cases}


def assess_validation(baseline: Sequence[dict], candidate: Sequence[dict], policy: ValidationPolicy) -> dict:
    """Keep raw score drops visible even when a configured threshold treats them as ties."""
    drops = {}
    for before, after in zip(baseline, candidate, strict=True):
        if before["case_id"] != after["case_id"]:
            raise ValueError("Validation must compare the same cases")
        if after["score"] < before["score"]:
            drops[before["case_id"]] = before["score"] - after["score"]
    baseline_mean = mean(row["score"] for row in baseline)
    candidate_mean = mean(row["score"] for row in candidate)
    summary = {"baseline_mean": baseline_mean, "candidate_mean": candidate_mean,
               "regressed_case_ids": list(drops), "max_case_score_drop": max(drops.values(), default=0.0)}
    if policy.min_correct_delta is not None or policy.trial_score_delta is not None:
        comparison = compare_validation(baseline, candidate, repeats=policy.repeats,
                                        minimum_correct_delta=policy.min_correct_delta,
                                        trial_score_delta=policy.trial_score_delta)
        accepted = comparison["accepted"]
        summary.update(acceptance_rule="net_improved_cases", validation_comparison=comparison)
    else:
        accepted = candidate_mean > baseline_mean and not drops
        summary["acceptance_rule"] = "higher_mean_without_regression"
    return {**summary, "state": "accepted" if accepted else "no_upgrade"}
