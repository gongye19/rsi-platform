"""Read native Skill Markdown without changing its original bytes."""

import yaml


def split_skill_document(path: str, baseline: str) -> tuple[str, str]:
    """Return the unmodified Markdown frontmatter and skill body."""
    lines = baseline.splitlines(keepends=True)
    try:
        end = next(i for i, line in enumerate(lines[1:], 1) if line.strip() == "---")
        metadata = yaml.safe_load("".join(lines[1:end]))
        valid = lines[0].strip() == "---" and isinstance(metadata, dict)
    except (StopIteration, yaml.YAMLError):
        valid = False
    if not valid or not all(isinstance(metadata.get(key), str) and metadata[key].strip()
                            for key in ("name", "description")):
        raise ValueError(f"Skill body optimization requires valid native frontmatter: {path}")
    return "".join(lines[:end + 1]), "".join(lines[end + 1:])
