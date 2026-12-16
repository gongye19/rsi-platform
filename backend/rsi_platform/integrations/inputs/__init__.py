"""Versioned inputs supplied to an optimizer as evidence."""

from .snapshot import InputSnapshot, load_input_snapshot, restore_input_snapshot

__all__ = ["InputSnapshot", "load_input_snapshot", "restore_input_snapshot"]
