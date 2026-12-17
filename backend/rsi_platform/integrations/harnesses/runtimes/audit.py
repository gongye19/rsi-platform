"""Read source inventories independently of the native bundle wire catalog."""

import tomllib
from importlib.resources import files

from rsi_platform.integrations.harnesses.capabilities import GROUPS
from rsi_platform.integrations.harnesses.runtimes.releases import resolve


def source_inventory(family: str, version: str) -> dict | None:
    release = resolve(family, version)
    path = files(__package__).joinpath(family.replace("-", "_"), "audits", f"{version}.toml")
    if not path.is_file():
        return None
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    if (data.get("schema") != "rsi.runtime-source-inventory.v1"
            or (data.get("family"), data.get("version"), data.get("commit")) != (family, version, release.source_commit)
            or not isinstance(data.get("scope"), str) or not data["scope"]):
        raise ValueError(f"Invalid source inventory identity for {family} {version}")
    components = data["surface"]
    ids = set()
    for item in components:
        fields = {"id", "capability_group", "label", "entry"}
        if (item.keys() != fields | {"sources"} or not all(isinstance(item[key], str) and item[key] for key in fields)
                or item["capability_group"] not in GROUPS or item["id"] in ids
                or not isinstance(item["sources"], list) or not item["sources"]
                or any(not isinstance(source, str) or not source.startswith("packages/") for source in item["sources"])):
            raise ValueError(f"Invalid or duplicate audited component for {family} {version}: {item}")
        ids.add(item["id"])
    if not ids:
        raise ValueError(f"Empty source inventory for {family} {version}")
    return {**data, "count": len(ids)}
