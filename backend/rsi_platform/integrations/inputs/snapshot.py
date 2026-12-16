"""Load and freeze an evidence source without depending on a Benchmark."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from rsi_platform.protocols.model import canonical, digest
from rsi_platform.protocols.validation import HEX, IDENTIFIER, required_text
from rsi_platform.protocols.trace import CANONICAL_TRACE_FORMAT, validate_trace

SCHEMA = "rsi.evidence.v1"


@dataclass(frozen=True)
class InputSnapshot:
    ref: str
    kind: str
    adapter: str
    digest: str
    _items: tuple[bytes, ...] = field(repr=False)

    @property
    def identity(self) -> dict:
        return {"ref": self.ref, "kind": self.kind, "adapter": self.adapter, "digest": self.digest}

    def __len__(self) -> int:
        return len(self._items)

    def document(self) -> dict:
        return {"schema": SCHEMA, "kind": self.kind, "items": [json.loads(item) for item in self._items]}

    def item(self, index: int) -> dict:
        return json.loads(self._items[index])


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate evidence JSON key")
    return result


def _invalid_number(value):
    raise ValueError(f"Unsupported evidence JSON number {value}")


def _json_document(source: dict, directory: Path) -> dict:
    if source.keys() - {"adapter", "path"}:
        raise ValueError("The JSON evidence source accepts only adapter and path")
    path = directory / Path(required_text(source, "path")).expanduser()
    try:
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_object, parse_constant=_invalid_number)
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f"Cannot read evidence file {path.name}: {exc}") from exc


def _validate_trace_item(item: dict) -> None:
    trace = item.get("trace")
    if not isinstance(trace, dict) or trace.get("format") != CANONICAL_TRACE_FORMAT:
        raise ValueError(f"Archived Trace evidence requires {CANONICAL_TRACE_FORMAT}")
    receipt = item.get("receipt")
    if receipt is not None and (not isinstance(receipt, dict) or not isinstance(receipt.get("binding"), dict)):
        raise ValueError("Invalid archived Trace receipt")
    try:
        validate_trace(trace, required_text(item, "request_id"), receipt=receipt, error=item.get("error"))
    except (KeyError, TypeError) as exc:
        raise ValueError("Incomplete archived Trace record") from exc


_ADAPTERS = {"json@v1": _json_document}
_VALIDATORS = {"trace": _validate_trace_item}


def load_input_snapshot(reference: str, registration: dict, directory: Path) -> InputSnapshot:
    kind = required_text(registration, "kind")
    if not IDENTIFIER.fullmatch(kind):
        raise ValueError(f"Invalid evidence kind for {reference}")
    source = registration.get("source")
    if not isinstance(source, dict):
        raise ValueError(f"Evidence {reference} requires a source table")
    adapter = source.get("adapter", "json@v1")
    if not isinstance(adapter, str) or adapter not in _ADAPTERS:
        raise ValueError(f"Unsupported evidence adapter for {reference}")
    expected = registration.get("expected_digest")
    if expected is not None and (not isinstance(expected, str) or HEX.fullmatch(expected) is None):
        raise ValueError(f"Invalid expected evidence digest for {reference}")
    return _freeze(reference, kind, adapter, _ADAPTERS[adapter](source, directory), expected)


def restore_input_snapshot(identity: dict, directory: Path) -> InputSnapshot:
    if not isinstance(identity, dict) or set(identity) != {"ref", "kind", "adapter", "digest"}:
        raise ValueError("Invalid evidence identity in the experiment lock")
    expected = required_text(identity, "digest")
    if HEX.fullmatch(expected) is None:
        raise ValueError("Invalid archived evidence digest")
    document = _json_document({"path": f"{expected}.json"}, directory)
    return _freeze(required_text(identity, "ref"), required_text(identity, "kind"),
                   required_text(identity, "adapter"), document, expected)


def _freeze(reference, kind, adapter, document, expected):
    if (not isinstance(document, dict) or set(document) != {"schema", "kind", "items"}
            or document["schema"] != SCHEMA or document["kind"] != kind):
        raise ValueError(f"Evidence {reference} does not match its schema or registered kind")
    items = document["items"]
    if not isinstance(items, list) or not items or not all(isinstance(item, dict) for item in items):
        raise ValueError(f"Evidence {reference} requires a nonempty list of objects")
    validate = _VALIDATORS.get(kind)
    if validate is not None:
        for item in items:
            validate(item)
    actual = digest(document)
    if expected is not None and expected != actual:
        raise ValueError(f"Evidence {reference} does not match expected digest")
    return InputSnapshot(reference, kind, adapter, actual, tuple(canonical(item) for item in items))
