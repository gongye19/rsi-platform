"""Path constraints shared by native resources and Git delivery."""
from __future__ import annotations

import re
from pathlib import PurePosixPath


def relative_path(path: str) -> str:
    if (not isinstance(path, str) or not path or len(path) > 300 or
            not all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) and part.casefold() not in {".", "..", ".git"}
                    for part in path.split("/"))):
        raise ValueError("Expected a safe literal relative file path")
    return path


def check_distinct_paths(paths) -> None:
    normalized = [relative_path(path).casefold() for path in paths]
    names = set(normalized)
    if len(names) != len(normalized) or any(str(parent) in names for path in names for parent in PurePosixPath(path).parents):
        raise ValueError("File paths overlap")
