"""Lossless conversion between native files and named optimizer text components."""

from dataclasses import dataclass

from rsi_platform.integrations.harnesses.bundle import NativeBundle
from rsi_platform.integrations.harnesses.runtimes import text_edits_for
from rsi_platform.integrations.harnesses.skills import split_skill_document
from rsi_platform.integrations.optimizers.compatibility import edit_operation, match_target
from rsi_platform.integrations.optimizers.registry import AuthorOptimizer


@dataclass(frozen=True)
class TextSlot:
    path: str
    text: str
    prefix: str = ""
    absent: bool = False


class TextProjection:
    def __init__(self, bundle: NativeBundle, author: AuthorOptimizer):
        self.bundle = bundle
        self.slots: dict[str, TextSlot] = {}
        self.matches: dict[str, dict] = {}
        edits = text_edits_for(bundle.binding.family, bundle.binding.runtime_version)
        for grant in bundle.grants:
            if not grant.writable:
                continue
            spec = bundle.mappings[grant.id]
            baseline = bundle.projection.baseline.get(grant.projection)
            value_type = bundle.value_types[grant.id]
            match = match_target(author, spec, edits.get(spec), family=bundle.binding.family, version=bundle.binding.runtime_version,
                                 path=grant.path, selector=grant.selector,
                                 value_type="str" if grant.create and value_type is type(None) else value_type.__name__,
                                 operation=edit_operation(grant.label, create=grant.create))
            if grant.delete or match is None or match["role"] != grant.label:
                raise ValueError(f"AUTHOR_TARGET_UNSUPPORTED: {grant.id} for {author.id}")
            if match["status"] == "blocked":
                raise ValueError(f"AUTHOR_TARGET_UNSUPPORTED: {grant.id} blocked for {author.id}: {match['reference']}")
            if grant.label == "skill":
                if baseline is None:
                    raise ValueError("Skill body optimization requires a seeded SKILL.md with frontmatter")
                prefix, text = split_skill_document(grant.projection, baseline)
                slot = TextSlot(grant.projection, text, prefix)
            else:
                slot = TextSlot(grant.projection, baseline or "", absent=baseline is None)
            self.slots[grant.id] = slot
            self.matches[grant.id] = {**match, "path": grant.path}
        if author.target_limit is not None and len(self.slots) != author.target_limit:
            raise ValueError(f"{author.id} requires exactly {author.target_limit} writable target(s)")
        if not self.slots:
            raise ValueError(f"{author.id} requires at least one writable target")

    @property
    def seed(self) -> dict[str, str]:
        return {key: slot.text for key, slot in self.slots.items()}

    def materialize(self, values: dict):
        if not isinstance(values, dict) or values.keys() != self.slots.keys():
            raise ValueError("Author returned an unexpected component set")
        files = self.bundle.projection.baseline.copy()
        for key, value in values.items():
            if not isinstance(value, str):
                raise ValueError("Author returned a non-text component")
            slot = self.slots[key]
            if slot.absent and value == "":
                continue
            files[slot.path] = slot.prefix + value
        return self.bundle.candidate_files(files)
