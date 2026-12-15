"""Assemble business runners for archived protocols."""
import time
from dataclasses import asdict

from rsi_platform.integrations.businesses.connectors.http import DshBusiness, LockedBusiness, OpenCodeBusiness
from rsi_platform.integrations.harnesses.registry import LOCKED_PROTOCOLS, SKILL_PROTOCOL, require_locked_binding
from rsi_platform.integrations.harnesses.legacy.runtime import DshTextRow, LocalSkillBody, NativePrompt, OpenCodeRules
from rsi_platform.protocols.validation import check_fields, required_text


def legacy_runner(binding, runtime, component, http, path, timeout, poll):
    family, protocol = binding.family, binding.protocol
    if protocol in LOCKED_PROTOCOLS:
        artifact = required_text(runtime, "artifact_digest")
        lock, _ = require_locked_binding(binding, artifact)
        if runtime.get("allowed_operations") != [component.operation]:
            raise ValueError(f"OPERATION_NOT_ALLOWED: experiment must authorize precisely {component.operation}")
        capabilities = http.request("/v1/capabilities", deadline=time.monotonic() + timeout)
        check_fields(capabilities, {"runtime_lock": lock})
        slots = capabilities.get("slots")
        if not isinstance(slots, list):
            raise ValueError("Business capabilities must declare the available slots")
        matching = [slot for slot in slots if isinstance(slot, dict) and slot.get("binding") == asdict(binding)]
        if len(matching) != 1:
            raise ValueError("NO_COMPATIBLE_SLOT: business must expose exactly one matching binding")
        slot = matching[0]
        check_fields(slot, {"component": component.id, "operation": component.operation, "evidence": component.evidence})
        factory = LocalSkillBody if protocol == SKILL_PROTOCOL else NativePrompt
        adapter = factory(binding, artifact, required_text(slot, "baseline"))
        check_fields(slot, {"base_digest": adapter.base_digest})
        service = LockedBusiness(http, adapter, timeout, poll)
    elif family == "opencode" and protocol == OpenCodeRules.protocol:
        if binding.slot != OpenCodeRules.slot:
            raise ValueError("The OpenCode demo bridge supports project/AGENTS.md")
        baseline = (path.parent / required_text(runtime, "baseline_file")).read_text(encoding="utf-8")
        adapter = OpenCodeRules(binding, baseline)
        service = OpenCodeBusiness(http, adapter, timeout, poll)
    elif family == "dsh" and protocol == DshTextRow.protocol:
        profile, field = required_text(runtime, "profile"), required_text(runtime, "field")
        base_row = runtime.get("base_row")
        if base_row is None:
            capabilities = http.request("/v1/capabilities", deadline=time.monotonic() + timeout)
            check_fields(capabilities, {"binding": asdict(binding), "profile": profile, "field": field})
            base_row = capabilities["base_row"]
        adapter = DshTextRow(binding, profile, field, base_row)
        service = DshBusiness(http, adapter, timeout, poll)
    else:
        raise ValueError("Unsupported runtime family or component protocol")
    return adapter, service
