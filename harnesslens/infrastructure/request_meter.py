"""Durable allowance shared by all model proxies for one TRAIN comparison."""

import fcntl
import os
from contextlib import contextmanager
from pathlib import Path

from harnesslens.core.artifacts import read_json, write_json


class RequestLimitReached(RuntimeError):
    pass


def comparison_request_limit(environment=None) -> int:
    source = os.environ if environment is None else environment
    raw = str(source.get('HAI_COMPARISON_REQUEST_LIMIT', '48')).strip()
    if not raw.isdecimal() or int(raw) < 1:
        raise ValueError('HAI_COMPARISON_REQUEST_LIMIT must be a positive integer')
    return int(raw)


@contextmanager
def _locked(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield path


def open_meter(path: Path, limit: int) -> Path:
    if limit <= 0:
        raise ValueError('Comparison request limit must be positive')
    with _locked(path) as target:
        state = read_json(target)
        if state is None:
            write_json(target, {'limit': limit, 'started_requests': 0})
        elif state['limit'] != limit:
            raise ValueError('Comparison request limit differs from its durable receipt')
    return path


def check_meter(path: Path, *, claim: bool = False) -> None:
    with _locked(path) as target:
        state = read_json(target)
        if state is None:
            raise RuntimeError('Comparison request receipt is missing')
        if state['started_requests'] >= state['limit']:
            raise RequestLimitReached(f"Comparison request limit reached ({state['limit']}); see {target}")
        if claim:
            state['started_requests'] += 1
            write_json(target, state)
