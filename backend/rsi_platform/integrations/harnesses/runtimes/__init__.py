"""Resolve runtime-specific resources and native edit rules."""

from importlib.resources import files

from rsi_platform.integrations.harnesses.runtimes.mappings import catalog_revision, specs_for, text_edits_for
from rsi_platform.integrations.harnesses.runtimes.opencode import edits as opencode_edits

__all__ = ["catalog_revision", "native_edit_source", "native_edits_for", "specs_for", "text_edits_for"]


def native_edits_for(family: str):
    if family == "opencode":
        return opencode_edits
    raise ValueError(f"Native edit validation is unavailable for runtime {family}")


def native_edit_source(family: str):
    """Pin the same validator used for native candidate edits."""
    module = native_edits_for(family)
    return files(module.__package__).joinpath("edits.py")
