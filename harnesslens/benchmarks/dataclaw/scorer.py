"""Deterministic host scorer for the selected scalar DataClaw questions."""

from decimal import Decimal
import re
import unicodedata


NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
LABELS = {
    "yes": "yes", "是": "yes", "no": "no", "否": "no",
    "equal": "equal", "same": "equal", "相等": "equal", "相同": "equal",
}


def normalize(value):
    return unicodedata.normalize("NFKC", str(value)).strip().casefold()


def grade_answer(reference, answer):
    expected, actual = normalize(reference), normalize(answer)
    if NUMBER.fullmatch(expected):
        if len(actual) > 100 or not NUMBER.fullmatch(actual):
            return 0.0
        # Bound the exponent before constructing a Decimal from agent output.
        exponent = actual.partition("e")[2]
        if exponent and abs(int(exponent)) > 300:
            return 0.0
        left, right = Decimal(expected), Decimal(actual)
        tolerance = max(Decimal("1e-12"), abs(left) * Decimal("1e-12"))
        return float(abs(left - right) <= tolerance)
    expected, actual = (re.sub(r"[\W_]+", "", text) for text in (expected, actual))
    return float(bool(actual) and LABELS.get(expected, expected) == LABELS.get(actual, actual))
