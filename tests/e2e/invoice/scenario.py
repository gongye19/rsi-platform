"""Data and resource locations used by the invoice integration fixture."""

BASE = "Report quantity times unit_price_cents."
BETTER = BASE + " Then subtract adjustment_cents from the gross."
SKILL_PATH = "skills/invoice-check/SKILL.md"
BASE_SKILL = "---\nname: invoice-check\ndescription: Calculate the invoice.\n---\n" + BASE
PERSONA_SELECTOR = ["system-prompt", "config", "personaPrefix"]
OPENCODE_AGENT_FILE = "project/opencode.json"
