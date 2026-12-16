"""Data and resource locations used by the invoice integration fixture."""

from rsi_platform.receiver import opencode_uses_v1_config

BASE = "Report quantity times unit_price_cents."
BETTER = BASE + " Then subtract adjustment_cents from the gross."
SKILL_NAME = "invoice-check"
SKILL_PATH = f"skills/{SKILL_NAME}/SKILL.md"
BASE_SKILL = "---\nname: invoice-check\ndescription: Calculate the invoice.\n---\n" + BASE
OPENCODE_AGENT_FILE = "project/opencode.json"


def agent_prompt_selector(version: str) -> tuple[str, str, str]:
    if opencode_uses_v1_config(version):
        return "agent", "invoice-auditor", "prompt"
    return "agents", "invoice-auditor", "system"
