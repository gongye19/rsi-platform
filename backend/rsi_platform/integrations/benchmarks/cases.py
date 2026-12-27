"""Validate the case rows of a Benchmark split and keep splits disjoint."""
from dataclasses import replace

from rsi_platform.integrations.benchmarks.contracts import Case, private_keys
from rsi_platform.integrations.benchmarks.graders.local import valid_expected
from rsi_platform.protocols.model import digest


def parse_cases(rows, split: str, *, method: str, requires_question: bool = True,
                fixture_ids: frozenset[str] | None = None) -> tuple[Case, ...]:
    """Validate the numbered rows of one split. The split must not be empty."""
    cases: list[Case] = []
    names: set[str] = set()
    for number, item in rows:
        fields = {"id", "split", "public", "expected"}
        optional = {"tags"} | ({"fixture_ids"} if fixture_ids is not None else set())
        if not isinstance(item, dict) or not fields <= item.keys() <= fields | optional:
            raise ValueError(f"Invalid benchmark fields at line {number}")
        tags = item.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(tag, str) and tag.strip() for tag in tags):
            raise ValueError(f"Invalid benchmark tags at line {number}")
        case = Case(item["id"], item["split"], item["public"], item["expected"], tuple(tags))
        if (not isinstance(case.id, str) or not case.id or case.id in names or case.split != split
                or not isinstance(case.public, dict)
                or (case.expected is not None if method == "http" else not valid_expected(method, case.expected))
                or (requires_question and (not isinstance(case.public.get("question"), str) or not case.public["question"].strip()))
                or private_keys(case.public)):
            raise ValueError(f"Invalid benchmark case at line {number}")
        if method == "mock_rubric":
            if set(case.public) != {"question"}:
                raise ValueError("Workflow tasks require only question text. Run preflight to refresh the snapshot.")
            case = replace(case, version_id=case.expected["version_id"])
        if fixture_ids is not None:
            refs = item.get("fixture_ids", [])
            if not isinstance(refs, list) or not all(isinstance(ref, str) and ref in fixture_ids for ref in refs):
                raise ValueError(f"Unknown benchmark fixture at line {number}")
        names.add(case.id)
        cases.append(case)
    if not cases:
        raise ValueError(f"The benchmark requires a nonempty {split} split")
    return tuple(cases)


def validate_split_isolation(search_cases, validation_cases):
    if {case.id for case in validation_cases} & {case.id for case in search_cases}:
        raise ValueError("Benchmark case IDs overlap across splits")
    if {digest(case.public) for case in validation_cases} & {digest(case.public) for case in search_cases}:
        raise ValueError("Benchmark public inputs overlap across splits")
