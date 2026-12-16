"""Timestamped, payload-free progress for one CLI invocation and its worker threads."""
from __future__ import annotations

import logging
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_logger: ContextVar[logging.Logger | None] = ContextVar("rsi_progress", default=None)


@contextmanager
def progress_log(path: Path | None = None, *, quiet: bool = False):
    # asyncio.to_thread copies this context. Concurrent runs never share a file handler.
    parent = _logger.get()
    logger = logging.Logger("rsi.progress", logging.INFO)
    logger.parent = parent
    handler = (logging.FileHandler(path, mode="x", encoding="utf-8") if path is not None
               else logging.StreamHandler(sys.stderr))
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    if not quiet:
        logger.addHandler(handler)
    token = _logger.set(logger)
    try:
        yield
    finally:
        _logger.reset(token)
        handler.close()


def progress(message: str, *args) -> None:
    logger = _logger.get()
    if logger is not None:
        logger.info(message, *args)
