"""Read-only TRAIN evidence manifests with lossless, bounded message pages."""
from __future__ import annotations

import json
import hashlib
import posixpath
from pathlib import Path, PurePosixPath
from typing import Mapping
from harnesslens.core.artifacts import canonical_json_bytes, read_json, write_json, content_digest

PAGE_CHARS = 12000
ANALYZER_EVIDENCE_BYTES = 32000
ANALYZER_TRIAL_LIMIT = 8
ANALYZER_PAGED_BYTES = 512000
VISIBLE_MESSAGE_FIELDS = (
    "role", "content", "tool_calls", "tool_call_id", "call_id", "name", "tool_name", "tool_arguments", "is_error",
)


def recorded_submission(trial):
    diagnostic = trial.get("grader_diagnostic")
    diagnostic = diagnostic if isinstance(diagnostic, Mapping) else {}
    source = str(trial.get("submission_source") or diagnostic.get("submission_source") or "unknown")
    answer = trial.get("answer") if source in {"artifact", "response", "final_response", "adapter_answer"} else None
    return source, answer


def delivery_observation(trial, *, expected_artifact=None, interactions=()):
    """Describe recorded delivery separately from score or conversational claims."""
    source, answer = recorded_submission(trial)
    execution = trial.get("execution_diagnostic") or {}
    execution = execution if isinstance(execution, Mapping) else {}
    expected = execution.get("expected_output_artifact") or expected_artifact
    grader = trial.get("grader_diagnostic") or {}
    grader = grader if isinstance(grader, Mapping) else {}
    dimensions = grader.get("score_dimensions") or {}
    dimensions = dimensions if isinstance(dimensions, Mapping) else {}
    completeness = next((value for key, value in dimensions.items()
                         if key.casefold() == 'completeness' and type(value) in (int, float)), None)
    state = "unknown"
    details = {"state": state, "submission_source": source}
    if expected:
        details["expected_artifact"] = expected
    if source == "artifact" and isinstance(answer, str):
        if not answer.strip():
            state = "empty_artifact"
        elif completeness is not None and completeness == 1:
            state = "complete"
        elif completeness is not None and 0 <= completeness < 1:
            state = "partial"
            details["observed_completeness_score"] = completeness
        else:
            state = "artifact_present"
    elif source in {"response", "final_response"} and expected:
        state = "not_written"
        for action in interactions:
            arguments = action.get("arguments") or {}
            if not isinstance(arguments, Mapping):
                continue  # A preview or unparsed tool argument is not proof of a path.
            location = arguments.get("filePath") or arguments.get("path")
            if isinstance(location, str):
                location = posixpath.normpath(location)
            if (str(action.get("tool", "")).lower() == "write" and action.get("write_confirmed")
                    and isinstance(location, str) and PurePosixPath(location).name == PurePosixPath(expected).name
                    and location != expected and not location.endswith('/' + expected)):
                state = "wrong_location"
                details.update(written_path=location, evidence_sequence=action["sequence"])
                break
    if execution.get("finish_reason"):
        details["finish_reason"] = execution["finish_reason"]
    details["state"] = state
    return details


def train_trial_bindings(index, refs):
    """Bind selected references to their frozen, agent-visible TRAIN evidence."""
    wanted = set(refs)
    locations = index.get('trajectory_paths_by_evidence') or {}
    trials = {}
    for task, task_refs in (index.get('evidence_by_task') or {}).items():
        for ref in wanted.intersection(task_refs):
            if ref not in locations:
                continue
            path = Path(locations[ref])
            if path.stat().st_size > 8 * 1024 * 1024:
                continue
            raw_bytes = path.read_bytes()
            raw = json.loads(raw_bytes)
            if raw.get('task_id') != task or raw.get('scope') != 'TRAIN' or ref in trials:
                raise ValueError('Trial citation must match frozen TRAIN task identity')
            if ref.startswith('ev_harnesslens_') and ref != 'ev_harnesslens_' + hashlib.sha256(raw_bytes).hexdigest():
                raise ValueError('Trial citation source changed after archiving')
            _, submission = recorded_submission(raw)
            trials[ref] = {
                'task_id': task, 'trial': raw.get('trial'), 'role': 'reference',
                'outcome': (index.get('outcomes') or {}).get(ref),
                'submission': submission, 'messages': raw.get('messages') or [],
                'delivery': (index.get('delivery_by_evidence') or {}).get(ref) or delivery_observation(raw),
            }
    return trials


def trial_binding_table(trials):
    return {ref: {key: row[key] for key in ('task_id', 'trial', 'role', 'outcome', 'delivery')}
            for ref, row in trials.items()}


def validate_trial_citation(citation, trials):
    if not isinstance(citation, Mapping):
        raise ValueError('Provide a structured TRAIN citation')
    ref = citation.get('evidence_ref')
    trial = trials.get(ref) if isinstance(ref, str) else None
    if trial is None or any(citation.get(key) != trial[key] for key in ('task_id', 'trial', 'role', 'outcome')):
        raise ValueError('Citation task, trial, role or recorded outcome differs from its TRAIN reference')
    quote = citation.get('quote')
    if not isinstance(quote, str) or not quote.strip() or len(quote) > 500:
        raise ValueError('Citation requires a short exact source quote')
    source = citation.get('source')
    if source == 'submission':
        values = [trial['submission']]
    elif source == 'delivery':
        values = [json.dumps(trial['delivery'], ensure_ascii=False, sort_keys=True)]
    elif source == 'message':
        sequence = citation.get('sequence')
        messages = trial['messages']
        if type(sequence) is not int or not 0 <= sequence < len(messages):
            raise ValueError('Citation message sequence was not recorded for this trial')
        message = messages[sequence]
        if not isinstance(message, Mapping) or message.get('role') not in {'user', 'assistant', 'tool', 'function'}:
            raise ValueError('Only agent-visible TRAIN messages can be cited')
        values = [message.get('content'), json.dumps({key: message[key] for key in VISIBLE_MESSAGE_FIELDS
                                                    if key in message}, ensure_ascii=False, sort_keys=True)]
    else:
        raise ValueError('Citation source must be message, submission or delivery')
    if not any(isinstance(text, str) and quote in text for text in values):
        raise ValueError('Citation quote was not found at the declared TRAIN source')
    return ref


def task_manifest_path(directory, task_id):
    """Keep the full task namespace, without interpreting it as a host path."""
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("evidence requires a nonempty task identity")
    return Path(directory) / content_digest({"task_id": task_id}) / "manifest.json"


def _write_frozen(path, value):
    if Path(path).exists():
        if read_json(path) != value:
            raise ValueError("frozen evidence content or identity changed")
        return Path(path)
    return write_json(path, value)


def paged_bundle(source, *, destination, messages_by_ref):
    bundle = source if isinstance(source, Mapping) else read_json(source)
    refs = [trial["evidence_id"] for trial in bundle.get("trials", [])]
    if len(refs) != len(set(refs)) or set(refs) != set(messages_by_ref):
        raise ValueError("message pages must match distinct source trial identities")
    trials = []
    for trial in bundle.get("trials", []):
        # Keep the actual scored agent output, score and execution facts in the index.
        trials.append({k: v for k, v in trial.items() if k not in {
            "tool_interactions", "assistant_observations", "user_messages", "unabridged_messages"}})
    pages = write_message_pages(destination, {
        ref: dict(enumerate(messages)) for ref, messages in messages_by_ref.items()
    })
    manifest = {"task_id": bundle["task_id"], "query": bundle.get("query", ""),
                "trials": trials, "message_pages": pages,
                "evidence_access": "Index is not the full trajectory. Read pages around the decision/tool results you need; reconstruct multi-part messages in part order. State missing/unread required evidence rather than infer it. Only agent-visible messages are paged, never host reference answers."}
    # Small evidence retains full messages as before, large evidence uses the page index.
    if len(json.dumps(messages_by_ref, ensure_ascii=False).encode()) <= 24000:
        manifest["unabridged_messages"] = messages_by_ref
    return _write_frozen(destination, manifest)


def write_message_pages(destination, messages_by_ref):
    """Archive selected messages while retaining their original trace sequence."""
    pages = []
    for ref, messages in messages_by_ref.items():
        for sequence, message in sorted(messages.items()):
            text = json.dumps(message, ensure_ascii=False, sort_keys=True)
            fragments = [text[i:i + PAGE_CHARS] for i in range(0, len(text), PAGE_CHARS)]
            for part, fragment in enumerate(fragments):
                page_id = f"{content_digest(ref)[:12]}-m{sequence:04d}-p{part:03d}"
                path = Path(destination).parent / "pages" / (page_id + ".json")
                _write_frozen(path, {"evidence_ref": ref, "sequence": sequence,
                                 "part": part, "parts": len(fragments),
                                 "message_json_fragments": [fragment[i:i+800] for i in range(0, len(fragment), 800)]})
                pages.append({"page_id": page_id, "evidence_ref": ref, "sequence": sequence,
                              "part": part, "parts": len(fragments), "role": message.get("role"),
                              "path": str(path.resolve()),
                              "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
                if "trace_sequence" in message:
                    pages[-1]["trace_sequence"] = message["trace_sequence"]
    return pages


def admission_evidence(run_root, index):
    """Every frozen TRAIN task is addressable, including independent controls."""
    run_root = Path(run_root)
    source_paths = index.get("task_bundle_paths", [])
    # Small synthetic/legacy runs can lack retained bundles; do not invent any evidence.
    paths = []
    seen_tasks = set()
    seen_refs = set()
    for source in source_paths:
        bundle = read_json(source)
        task_id = bundle["task_id"]
        if task_id in seen_tasks:
            raise ValueError("duplicate task identity in admission evidence")
        seen_tasks.add(task_id)
        by_ref = {}
        for trial in bundle.get("trials", []):
            # The original packet's tool interactions are already agent-visible; include them
            # as pages without ever opening a dataset reference or host grader.
            ref = trial["evidence_id"]
            if ref in seen_refs:
                raise ValueError("duplicate trial identity in admission evidence")
            seen_refs.add(ref)
            if index.get("evidence_by_task") is not None and ref not in index["evidence_by_task"].get(task_id, []):
                raise ValueError("admission evidence differs from its frozen TRAIN trial identity")
            trajectory = (index.get("trajectory_paths_by_evidence") or {}).get(ref)
            if trajectory:
                raw = read_json(trajectory)
                if raw.get("task_id") != bundle["task_id"] or raw.get("scope") != "TRAIN":
                    raise ValueError("admission evidence must match its frozen TRAIN task")
                by_ref[ref] = raw.get("messages", [])
            else:
                by_ref[ref] = [{"role": "evidence", "content": trial,
                               "limitation": "Legacy compact evidence only; unabridged messages unavailable"}]
        destination = task_manifest_path(run_root / "experience" / "admission_inputs", task_id)
        paths.append(str(paged_bundle(source, destination=destination, messages_by_ref=by_ref).resolve()))
    return paths


def evidence_locations(passage):
    """Keep optional message pointers scoped to the passage's cited trials."""
    refs = set(passage.get("evidence_refs") or ())
    locations = passage.get("evidence_locations")
    if not isinstance(locations, list):
        return []
    valid = dict.fromkeys(
        (location["evidence_ref"], location["sequence"])
        for location in locations
        if isinstance(location, Mapping)
        and isinstance(location.get("evidence_ref"), str)
        and location["evidence_ref"] in refs
        and type(location.get("sequence")) is int
        and location["sequence"] >= 0
    )
    return [{"evidence_ref": ref, "sequence": sequence} for ref, sequence in list(valid)[:8]]


def analyzer_evidence(index, experiences, *, side, max_bytes, categories=(), page_root=None):
    """Select original TRAIN excerpts for the proposal call without adding a model stage."""
    if not index or max_bytes <= 0:
        return [], []
    by_task = index.get("evidence_by_task", {})
    task_ids = index.get("task_ids", ())
    tasks = set(task_ids)
    bundles = dict(zip(task_ids, index.get("task_bundle_paths", ())))
    task_by_ref = {ref: task for task, refs in by_task.items() if task in tasks for ref in refs}
    sources = index.get("trajectory_paths_by_evidence", {})
    outcomes = index.get("outcomes", {})
    preferred = "fail" if side == "adjustment" else "pass"
    focus_by_ref = {}
    for experience in experiences:
        for location in evidence_locations(experience):
            focus_by_ref.setdefault(location["evidence_ref"], set()).add(location["sequence"])
    cited = [list(dict.fromkeys(ref for ref in item.get("evidence_refs", ()) if ref in task_by_ref))
             for item in experiences]
    # Give each passage a source trial before using extra slots for contrasts.
    ranked = [sorted(refs, key=lambda ref: outcomes.get(ref) != preferred) for refs in cited if refs]
    primary = list(dict.fromkeys(refs[0] for refs in ranked))
    contrasts = []
    for ref in primary:
        options = [other for other in by_task[task_by_ref[ref]] if outcomes.get(other) in {"pass", "fail"}
                   and outcomes.get(other) != outcomes.get(ref)]
        if options:
            contrasts.append(options[0])
    if primary and not contrasts:
        source_tasks = {task_by_ref[ref] for ref in primary}
        peers = sorted({task for category in categories if source_tasks.intersection(category.get("task_ids", ()))
                        for task in category.get("task_ids", ()) if task in tasks and task not in source_tasks})
        contrast = next((ref for task in peers for ref in by_task.get(task, ())
                         if ref in sources and outcomes.get(ref) == ("pass" if preferred == "fail" else "fail")), None)
        if contrast:
            contrasts.append(contrast)
    ordered = dict.fromkeys([*primary, *contrasts, *(ref for refs in ranked for ref in refs)])
    limit = min(ANALYZER_TRIAL_LIMIT, max_bytes // 2400)
    selected = [ref for ref in ordered if ref in sources][:limit]
    if not selected:
        return [], []

    # The same bounded payload works for controllers with and without a file reader.
    per_trial = min(7000, (max_bytes - len(selected) - 2) // len(selected))
    clips, manifests = [], []
    page_bytes = ANALYZER_PAGED_BYTES
    for ref in selected:
        path = Path(sources[ref])
        if path.stat().st_size > 8 * 1024 * 1024:
            continue
        raw_bytes = path.read_bytes()
        trial = json.loads(raw_bytes)
        if trial.get("scope") != "TRAIN" or trial.get("task_id") != task_by_ref[ref]:
            raise ValueError("Analyzer evidence must match its frozen TRAIN trial")
        digest = hashlib.sha256(raw_bytes).hexdigest()
        if ref.startswith("ev_harnesslens_") and ref != f"ev_harnesslens_{digest}":
            raise ValueError("Analyzer evidence content changed after the trial was archived")
        task = task_by_ref[ref]
        bundle = read_json(bundles[task], default={}) if task in bundles else {}
        if bundle and bundle.get("task_id") != task:
            raise ValueError("Analyzer question must match its frozen TRAIN task")
        query = bundle.get("query") or ""
        query_text = query if isinstance(query, str) else json.dumps(query, ensure_ascii=False)
        messages = [
            (i, {key: message[key] for key in VISIBLE_MESSAGE_FIELDS if key in message})
            for i, message in enumerate(trial.get("messages") or [])
            if isinstance(message, Mapping) and message.get("role") in {"user", "assistant", "tool", "function"}
        ]
        user_positions = [i for i, (_, message) in enumerate(messages) if message["role"] == "user"]
        task_positions = list(dict.fromkeys(user_positions[:1] + user_positions[-1:]))
        source, answer = recorded_submission(trial)
        focus = set(focus_by_ref.get(ref, ()))
        clip = {"evidence_ref": ref, "task_id": task, "outcome": outcomes.get(ref),
                "query": query_text[:600] if len(query_text) > 600 else query,
                "query_excerpt": len(query_text) > 600,
                "reward": trial.get("reward"), "termination": trial.get("termination"),
                "sha256": digest, "submission_source": source, "graded_submission": answer,
                "delivery": (index.get("delivery_by_evidence") or {}).get(ref) or delivery_observation(trial),
                "message_count": len(messages), "messages": [], "excerpt_status": "partial"}
        if focus:
            clip["requested_sequences"] = sorted(focus)
        if len(canonical_json_bytes(clip)) > per_trial // 3 and isinstance(answer, str):
            clip["graded_submission"] = answer[: min(700, per_trial // 10)]
            clip["graded_submission_excerpt"] = True
        # Keep the recorded user requirements, submission and original actions available on demand.
        # Each trial gets its own manifest so loading a control does not expose unrelated tasks.
        if page_root is not None and page_bytes > 0:
            originals = [{**message, "trace_sequence": sequence} for sequence, message in messages]
            trial_summary = {"evidence_id": ref, "outcome": outcomes.get(ref), "reward": trial.get("reward"),
                             "termination": trial.get("termination"), "submission_source": source,
                             "graded_submission": answer}
            trial_summary["delivery"] = clip["delivery"]
            if isinstance(answer, str) and len(answer.encode()) > 4096:
                trial_summary["graded_submission"] = answer[:700]
                trial_summary["graded_submission_excerpt"] = True
                originals.append({"role": "submission", "content": answer})
            size = len(canonical_json_bytes([query, originals, trial_summary]))
            requested = focus.union(messages[i][0] for i in task_positions)
            if size > page_bytes:
                trial_summary["source_messages_partial"] = True
                size = len(canonical_json_bytes([query, [], trial_summary]))
                focused_messages = sorted(
                    (message for message in originals if message["role"] == "submission"
                     or message.get("trace_sequence") in requested),
                    key=lambda message: (message["role"] != "submission", message.get("trace_sequence") not in focus),
                )
                originals = []
                for message in focused_messages:
                    added = len(canonical_json_bytes(message)) + 1
                    if size + added <= page_bytes:
                        originals.append(message)
                        size += added
                originals.sort(key=lambda message: ("trace_sequence" not in message, message.get("trace_sequence", 0)))
            if (originals or answer is not None) and size <= page_bytes:
                source_id = {"trial": ref, "content": digest}
                if trial_summary.get("source_messages_partial"):
                    source_id["sequences"] = [message.get("trace_sequence") for message in originals]
                destination = Path(page_root) / content_digest(source_id) / "manifest.json"
                manifests.append(str(paged_bundle(
                    {"task_id": task, "query": query, "trials": [trial_summary]},
                    destination=destination, messages_by_ref={ref: originals},
                )))
                page_bytes -= size
        # Read chronological samples throughout long traces. Keep neighboring actions and results
        # together when possible, and mark partial messages as verbatim JSON prefixes.
        remaining = per_trial - len(canonical_json_bytes(clip)) - 64
        if remaining < 0:
            continue
        complete = [{"sequence": sequence, "message": message} for sequence, message in messages]
        if len(canonical_json_bytes(complete)) <= remaining:
            clip["messages"] = complete
            clip["excerpt_status"] = "complete_for_user_agent_and_tool_messages"
        elif messages:
            pairs = min(max(1, remaining // 680), 6)
            starts = [round(i * (len(messages) - 1) / max(1, pairs - 1)) for i in range(pairs)]
            focused = [i for i, (sequence, _) in enumerate(messages) if sequence in focus][:6]
            sampled = {j for i in starts for j in (max(0, i - 1), i)} | {len(messages) - 1}
            positions = list(dict.fromkeys([*task_positions, *focused, *sorted(sampled)]))
            for offset, position in enumerate(positions):
                sequence, message = messages[position]
                entry = {"sequence": sequence, "message": message}
                size_limit = remaining // (len(positions) - offset)
                if position in task_positions:
                    size_limit = max(size_limit, min(1600, remaining // (len(task_positions) + 1)))
                if len(canonical_json_bytes(entry)) + 1 > size_limit:
                    if message["role"] == "user" and isinstance(message.get("content"), str):
                        entry = _user_message_excerpt(sequence, message["content"], size_limit)
                    else:
                        text = canonical_json_bytes(message).decode()
                        entry = {"sequence": sequence, "role": message["role"], "message_json_prefix": text[:max(0, (size_limit - 96) // 4)]}
                size = len(canonical_json_bytes(entry)) + 1
                if size <= remaining:
                    clip["messages"].append(entry)
                    remaining -= size
            clip["messages"].sort(key=lambda entry: entry["sequence"])
        clips.append(clip)
    return clips, manifests


def _user_message_excerpt(sequence, content, size_limit):
    """Keep both ends, since a recorded user prompt can end with submission constraints."""
    entry = {"sequence": sequence, "role": "user", "content_prefix": "", "content_suffix": ""}
    edge = max(0, (size_limit - len(canonical_json_bytes(entry)) - 1) // 2)
    while edge:
        candidate = {**entry, "content_prefix": content[:edge], "content_suffix": content[-edge:]}
        if len(canonical_json_bytes(candidate)) + 1 <= size_limit:
            return candidate
        edge //= 2
    return entry
