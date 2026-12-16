"""The file projection and authorized edits for a bound candidate."""
from __future__ import annotations

from dataclasses import dataclass

from rsi_platform.integrations.harnesses.native_files import MAX_FILE_BYTES, check_distinct_paths, relative_path


@dataclass(frozen=True)
class Resource:
    path: str
    label: str
    baseline: str | None
    writable: bool
    create: bool = False
    delete: bool = False


class Projection:
    def __init__(self, resources: tuple[Resource, ...]):
        self.resources = {relative_path(item.path): item for item in resources}
        if len(resources) != len(self.resources) or not resources:
            raise ValueError("Projection requires unique named files")
        check_distinct_paths(self.resources)
        if not any(item.writable for item in resources):
            raise ValueError("NO_COMPATIBLE_SLOT: projection needs a writable resource")
        self.baseline = {item.path: item.baseline for item in resources if item.baseline is not None}

    def check(self, files: dict[str, str]) -> None:
        if files.keys() - self.resources.keys():
            raise ValueError("Snapshot added files outside the approved projection")
        for item in self.resources.values():
            value = files.get(item.path)
            if value == item.baseline:
                continue
            if (not item.writable or (item.baseline is None and not item.create)
                    or (value is None and not item.delete)):
                raise ValueError(f"OPERATION_NOT_ALLOWED: {item.path}")
            if value is not None and (not isinstance(value, str) or "\0" in value or len(value.encode()) > MAX_FILE_BYTES):
                raise ValueError(f"Projected file must be UTF-8 text of at most {MAX_FILE_BYTES} bytes: {item.path}")
