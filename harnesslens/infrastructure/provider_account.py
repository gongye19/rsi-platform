"""Run-attempt receipt for explicit provider billing or quota refusal."""

import fcntl
import json
import time
from pathlib import Path

from harnesslens.core.artifacts import read_json, write_json


OUTCOME = "provider_account_error"
_ACCOUNT_CODES = {
    "billing_error", "billing_disabled", "insufficient_quota", "quota_exhausted", "insufficient_balance",
    "1113", "1308", "1309", "1310", "1311", *map(str, range(1313, 1322)),
}


class ProviderAccountError(RuntimeError):
    """Provider action is required before the analysis attempt can continue."""


def account_error_code(status, body):
    if status not in {402, 403, 429}:
        return ""
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
        return ""
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    error = error if isinstance(error, dict) else payload
    for field in ("code", "type"):
        code = str(error.get(field) or "").strip().lower()
        if code in _ACCOUNT_CODES:
            return code
    return ""


def record_account_error(path, *, status, code, trace, call_index):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not path.exists():
            write_json(path, {"kind": OUTCOME, "status": status, "code": code,
                              "trace": str(trace), "call_index": call_index, "at": time.time()})


def check_account_receipt(path):
    receipt = read_json(path)
    if receipt is not None:
        raise ProviderAccountError(
            f"Analysis provider rejected billing or quota: HTTP {receipt['status']} "
            f"({receipt['code']}); see {receipt['trace']}"
        )


def trace_account_error(path):
    """Read the typed terminal report even if it follows an earlier transient failure."""
    if not path.is_file():
        return ""
    with path.open(encoding="utf-8", errors="replace") as trace:
        for line in trace:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("failure_kind") == OUTCOME:
                return (f"Analysis provider rejected billing or quota: HTTP {event['upstream_status']} "
                        f"({event['error_code']}); see {path}")
    return ""
