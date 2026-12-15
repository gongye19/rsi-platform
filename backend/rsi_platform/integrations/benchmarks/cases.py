"""Validate Benchmark rows consistently across supported sources."""
from rsi_platform.integrations.benchmarks.contracts import PRIVATE_FIELDS, Case, private_keys
from rsi_platform.integrations.benchmarks.graders.local import valid_expected
from rsi_platform.protocols.model import digest


def parse_cases(rows, allowed: set[str], *, method: str, packaged: bool, requires_question: bool = True,
                fixture_ids: frozenset[str] | None = None) -> tuple[Case, ...]:
    cases: list[Case] = []
    names: set[str] = set()
    for number, item in rows:
        fields = {"id", "split", "public", "expected"}
        optional = ({"tags"} if packaged else set()) | ({"fixture_ids"} if fixture_ids is not None else set())
        if not isinstance(item, dict) or not fields <= item.keys() <= fields | optional:
            raise ValueError(f"Invalid benchmark fields at line {number}")
        tags = item.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(tag, str) and tag.strip() for tag in tags):
            raise ValueError(f"Invalid benchmark tags at line {number}")
        case = Case(item["id"], item["split"], item["public"], item["expected"], tuple(tags))
        if (not isinstance(case.id, str) or not case.id or case.id in names or case.split not in allowed
                or not isinstance(case.public, dict)
                or (case.expected is not None if method == "http" else not valid_expected(method, case.expected))
                or (requires_question and (not isinstance(case.public.get("question"), str) or not case.public["question"].strip()))
                or (private_keys(case.public) if packaged else PRIVATE_FIELDS & case.public.keys())):
            raise ValueError(f"Invalid benchmark case at line {number}")
        if packaged:
            digest({"public": case.public, "expected": case.expected})
        if fixture_ids is not None:
            refs = item.get("fixture_ids", [])
            if not isinstance(refs, list) or not all(isinstance(ref, str) and ref in fixture_ids for ref in refs):
                raise ValueError(f"Unknown benchmark fixture at line {number}")
        names.add(case.id)
        cases.append(case)
    if {case.split for case in cases} != allowed:
        raise ValueError(f"The benchmark requires nonempty splits: {', '.join(sorted(allowed))}")
    return tuple(cases)


def validate_split_isolation(search_cases, validation_cases):
    if {case.id for case in validation_cases} & {case.id for case in search_cases}:
        raise ValueError("Benchmark case IDs overlap across splits")
    if {digest(case.public) for case in validation_cases} & {digest(case.public) for case in search_cases}:
        raise ValueError("Benchmark public inputs overlap across splits")
