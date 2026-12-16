"""Which files a Harness may contain: safe paths, text only, bounded size and count."""
from __future__ import annotations

import re
from pathlib import PurePosixPath

MAX_FILE_BYTES = 65_536
MAX_FILES = 128


def relative_path(path: str) -> str:
    if (not isinstance(path, str) or not path or len(path) > 300 or
            not all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) and part.casefold() not in {".", "..", ".git"}
                    for part in path.split("/"))):
        raise ValueError(f"Expected a safe literal relative file path, got {str(path)[:200]!r}. "
                         "Use letters, digits, '_', '.', and '-' in each path segment")
    return path


def check_distinct_paths(paths) -> None:
    seen: dict[str, str] = {}
    for path in paths:
        name = relative_path(path).casefold()
        if name in seen:
            raise ValueError(f"File paths overlap: {seen[name]} and {path} differ only by case or repeat")
        seen[name] = path
    for name, path in seen.items():
        for parent in PurePosixPath(name).parents:
            if str(parent) in seen:
                raise ValueError(f"File paths overlap: {seen[str(parent)]} is both a file and a directory of {path}")


def checked_files(files: dict) -> dict[str, str]:
    if not isinstance(files, dict) or not 1 <= len(files) <= MAX_FILES:
        raise ValueError(f"Native bundle requires 1–{MAX_FILES} UTF-8 files")
    check_distinct_paths(files)
    for path, value in files.items():
        if not isinstance(value, str) or "\0" in value:
            raise ValueError(f"Native file must be UTF-8 text without NUL characters: {path}")
        if (size := len(value.encode())) > MAX_FILE_BYTES:
            raise ValueError(f"Native file is {size} bytes, above the {MAX_FILE_BYTES}-byte limit: {path}")
    return files


def decode_native_file(path: str, data: bytes) -> str:
    try:
        return data.decode()
    except UnicodeDecodeError:
        raise ValueError(f"Native file must be UTF-8 text, not binary: {path}") from None
