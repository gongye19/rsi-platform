"""Extract a single complete JSON answer from a model response."""
from __future__ import annotations

import json
import math
import re

_CONTAINER_START = re.compile(r"[{\[]")
_FENCE_LINE = re.compile(r"^[ \t]{0,3}(?:`{3,}|~{3,})(?:[ \t]*[\w-]+)?[ \t]*\r?$", flags=re.MULTILINE)
_CLOSING = {"{": "}", "[": "]"}


def _reject_constant(value):
    raise ValueError(f"Non-finite JSON number: {value}")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def _unique_pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON object key")
        value[key] = item
    return value


_DECODER = json.JSONDecoder(object_pairs_hook=_unique_pairs, parse_constant=_reject_constant, parse_float=_finite_float)


def _container_end(text, start):
    closing = []
    quoted = escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in _CLOSING:
            closing.append(_CLOSING[char])
        elif char in "]}":
            if closing.pop() != char or not closing:
                return index + 1
    return len(text)


def parse_json_output(text: str, container: type[dict] | type[list]):
    """Accept JSON alone or one complete matching container surrounded by prose."""
    text = text.strip()
    try:
        value = _DECODER.decode(text)
    except json.JSONDecodeError:
        pass
    else:
        if isinstance(value, container):
            return value
        raise ValueError("JSON answer has the wrong top-level type")

    found = None
    for section in _FENCE_LINE.split(text):
        offset = 0
        while match := _CONTAINER_START.search(section, offset):
            start = match.start()
            offset = _container_end(section, start)
            try:
                value = _DECODER.decode(section[start:offset])
            except json.JSONDecodeError:
                continue
            if isinstance(value, container):
                if found is not None:
                    raise ValueError("Multiple JSON answers")
                found = value
    if found is None:
        raise ValueError("No complete JSON answer")
    return found
