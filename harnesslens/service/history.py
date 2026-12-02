"""Convert real run artifacts into the existing method-independent UI contract."""
from graphlib import CycleError, TopologicalSorter
import hashlib
import heapq
import json
import re
from pathlib import Path

from .config import ROOT, run_id
from harnesslens.harnesses.opencode_components import COMPONENTS, config_component, config_leaves, file_component, artifact_values


def read(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def ordered_snapshots(root, recorded):
    snapshots = {}
    for path in sorted(root.glob("rollout_evidence/**/versions_percell/*/*/harness/opencode/workspace.json")):
        version = path.parents[2].name
        if version != "v0":
            snapshots.setdefault(version, path)

    parents = {}
    graph = TopologicalSorter()
    for version, path in snapshots.items():
        lineage = read(path.parents[2] / "lineage.json", {})
        parent = lineage.get("parent") or recorded.get(version, {}).get("parent_version") or "v0"
        parents[version] = parent
        graph.add(version, *((parent,) if parent in snapshots else ()))

    def order(version):
        return recorded.get(version, {}).get("iteration") or float("inf"), version

    try:
        graph.prepare()
    except CycleError:
        # Render valid branches even when historical lineage metadata is damaged.
        pass
    ready = []
    while graph.is_active():
        for version in graph.get_ready():
            heapq.heappush(ready, order(version))
        _, version = heapq.heappop(ready)
        graph.done(version)
        yield version, snapshots.pop(version), parents[version]
    for version in sorted(snapshots, key=order):
        yield version, snapshots[version], parents[version]


def history(identity):
    run_id(identity)
    root = ROOT / "runs/train" / identity
    known, versions, bundles, steps = {}, [], [], []
    components = []
    initial = read(root / "initial_harness.json", {})
    initial_root = Path(initial.get("snapshot_path") or root / "missing")
    if not initial_root.resolve().is_relative_to(root.resolve()):
        raise ValueError("Initial snapshot must stay inside the experiment")
    initial_files = grouped_files(read(initial_root / "harness/opencode/workspace.json", {}),
                                  read(initial_root / "harness/opencode/manifest.json", {}))
    for key, name in COMPONENTS:
        bid = key + "_baseline"
        files = sorted(initial_files[key], key=lambda item: (item["path"], item["content"]))
        digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest() if files else "baseline"
        known[(key, digest)] = bid
        components.append({"id": key, "name": name, "description": name, "baseline_version_id": bid})
        versions.append({"id": bid, "component_id": key, "label": "H0", "parent_id": None,
            "step": 0, "round": 0, "digest": digest, "present": bool(files),
            "files": [{"path": item["path"], "change": "snapshot", "diff": item["content"]} for item in files], "notes": "Frozen initial configuration"})
    current = {key: key + "_baseline" for key, _ in COMPONENTS}
    baseline = read(root / "baseline/bootstrap_event.json", {}).get("metrics", {})
    baseline_metrics = {k: v for k, v in baseline.items() if type(v) in {int, float}}
    if "pass_at_1" in baseline_metrics: baseline_metrics["score"] = baseline_metrics.get(baseline.get("primary_metric", "pass_at_1"), baseline_metrics["pass_at_1"])
    bundles.append({"id": "v0", "label": "H0", "step": 0, "round": 0, "components": dict(current),
                    "execution": {"status": "baseline"}, "metrics": baseline_metrics})
    steps.append({"index": 0, "round": 0, "label": "Initial version", "kind": "baseline", "bundle_id": "v0", "active_bundle_id": "v0"})
    bundle_components = {"v0": dict(current)}
    final = read(root / "submission/final.json", {})
    recorded = {row["candidate_version"]: row for row in final.get("iteration_history", []) if row.get("candidate_version")}
    # Until final publication, read the controller's actual persisted reviews.
    for decision in sorted((root / "main_agent").glob("iteration-*.json")):
        match = re.fullmatch(r"iteration-(\d+)", decision.stem)
        row = read(decision, {})
        if not match or not row.get("harness_version"):
            continue
        label = decision.stem
        review = read(root / "main_agent" / (label + "-confirmation-review.json")) or read(root / "main_agent" / (label + "-review.json"), {})
        recorded.setdefault(row["harness_version"], {"iteration": int(match[1]), "selected_version": review.get("selected_version"),
                            "parent_version": row.get("candidate", {}).get("parent_version")})
    checkpoint = read(root / "controller_state.json", {})
    latest = checkpoint.get("details", {}).get("record", {})
    if latest.get("candidate_version"):
        recorded[latest["candidate_version"]] = {**recorded.get(latest["candidate_version"], {}), **latest}
    for namespace, decision, fallback in (
        ("channel_preflight", "channel_preflight_failed", "Candidate did not pass component runtime preflight."),
        ("behavior_preflight", "behavior_preflight_deferred", "Local recovery evidence does not yet justify expansion."),
    ):
        for path in sorted((root / namespace).glob("*.json")):
            report = read(path, {})
            version = report.get("harness_version")
            match = re.match(r"iteration-(\d+)", path.stem)
            # An incomplete review (quota/network/malformed output) is pending,
            # not evidence that a candidate was evaluated and declined.
            complete = namespace != "behavior_preflight" or report.get("review_complete") is True
            if version and match and complete and report.get("passed") is False and not recorded.get(version, {}).get("review_decision"):
                proposal = read(root / "main_agent" / (f"iteration-{int(match[1]):02d}.json"), {})
                recorded[version] = {"iteration": int(match[1]), "selected_version": proposal.get("candidate", {}).get("parent_version") or proposal.get("parent_version"),
                    "review_decision": decision, "review_rationale": report.get("reason") or fallback}
    metrics = {}
    for record in sorted((root / "rollout").glob("*.json")):
        payload = read(record, {})
        if payload.get("harness_version") and "preflight" not in record.stem:
            raw = payload.get("metrics", {})
            metrics[payload["harness_version"]] = {key: value for key, value in raw.items() if type(value) in {int, float}}
            if raw.get("primary_metric") in raw:
                metrics[payload["harness_version"]]["score"] = raw[raw["primary_metric"]]
    for values in metrics.values():
        if "pass_at_1" in values: values.setdefault("score", values["pass_at_1"])
    decisions = []
    for version, path, parent_version in ordered_snapshots(root, recorded):
        snapshot = path.parents[2]
        record = recorded.get(version, {})
        # Unmapped snapshots share one unresolved group. Their mere creation
        # cannot be treated as proof of a completed/adopted optimizer round.
        round_number = record.get("iteration", 1)
        step_index = len(steps)
        parent = bundle_components.get(parent_version, bundle_components["v0"])
        grouped = grouped_files(read(path, {"files": []}), read(path.with_name("manifest.json"), {}))
        active = {}
        for key, _ in COMPONENTS:
            data = sorted(grouped[key], key=lambda item: (item["path"], item["content"]))
            digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest() if data else "baseline"
            vid = known.get((key, digest))
            if vid is None:
                vid = key + "_" + digest[:16]
                known[key, digest] = vid
                versions.append({"id": vid, "component_id": key, "label": version, "parent_id": parent[key],
                    "step": step_index, "round": round_number, "digest": digest, "present": bool(data),
                    "files": [{"path": item["path"], "change": "snapshot", "diff": item["content"]} for item in data],
                    "notes": "Recorded snapshot; bundle adoption does not establish independent component gains"})
            active[key] = vid
        current = active
        bundle_components[version] = dict(active)
        bundles.append({"id": version, "label": version, "step": step_index, "round": round_number,
            "components": active, "execution": {"status": (read(snapshot / "meta.json", {}) or {}).get("status", "candidate")}, "metrics": metrics.get(version, {})})
        steps.append({"index": step_index, "round": round_number, "label": version, "kind": "candidate", "bundle_id": version})
        selected = record.get("selected_version")
        if not selected and record.get("review_decision") in {"channel_preflight_failed", "behavior_preflight_deferred"}:
            selected = parent_version
        if record.get("review_decision"):
            decisions.append({"version_id": version, "step": step_index, "scope": "bundle",
                "outcome": "retained" if selected == version else "not_retained",
                "reason": record.get("review_rationale") or record["review_decision"],
                "evidence": record["review_decision"]})
        if selected in bundle_components:
            steps.append({"index": len(steps), "round": round_number, "label": "Recorded Harness selection", "kind": "select", "active_bundle_id": selected})
    selected = final.get("selected_version")
    if selected and any(bundle["id"] == selected for bundle in bundles):
        steps.append({"index": len(steps), "round": steps[-1]["round"], "label": "Final frozen version", "kind": "select", "active_bundle_id": selected})
    return {"schema_version": "1.0", "id": identity, "title": identity, "algorithm": "HarnessLens",
        "source": "historical", "notice": "Recorded experiment. Component snapshots do not establish independent gains. Candidate TRAIN task scopes may differ; inspect TEST results in the console.",
        "profile": {"id": "opencode-1.18.32", "runtime": "OpenCode", "version": "1.18.32"},
        "context": {"initial_ready": bool(initial)}, "components": components, "versions": versions, "bundles": bundles, "steps": steps, "decisions": decisions}


def read_text_json(text):
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def grouped_files(workspace, manifest):
    grouped = {key: [] for key, _ in COMPONENTS}
    config = {}
    for item in workspace.get("files", []):
        if item["path"] == "opencode.json": config = read_text_json(item["content"])
    for item in workspace.get("files", []):
        name, content = item["path"], item["content"]
        try:
            parts = artifact_values(item.get("scope", "project"), name, content, config)
        except ValueError:
            parts = {(file_component(item.get("scope", "project"), name), ""): content}
        for (owner, field), value in parts.items():
            if owner in grouped:
                grouped[owner].append({"path": name + ("#" + field if field else ""),
                                       "content": json.dumps(value, ensure_ascii=False) if field else value})
    from harnesslens.harnesses.native_candidate_runtime import apply_flat_config
    for field, value in config_leaves(apply_flat_config({}, manifest.get("config_patch") or {})):
        owner = config_component(field)
        if owner in grouped:
            grouped[owner].append({"path": "manifest/config_patch#" + field, "content": json.dumps(value, ensure_ascii=False)})
    for name, patch in manifest.get("tool_desc_patches", {}).items():
        if patch.get("desc"):
            grouped["tool_description"].append({"path": "manifest/tool_desc_patches#" + name, "content": patch["desc"]})
        if patch.get("params"):
            grouped["tool_parameter_description"].append({"path": "manifest/tool_desc_patches#" + name + ".params", "content": json.dumps(patch["params"], ensure_ascii=False)})
    for text in [*manifest.get("instructions", []), *manifest.get("prompt_appends", [])]:
        grouped["instructions_rules"].append({"path": "manifest/instructions", "content": text})
    return grouped
