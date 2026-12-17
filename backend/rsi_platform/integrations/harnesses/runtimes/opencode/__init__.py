"""OpenCode runtime configuration conventions."""

from rsi_platform.integrations.harnesses.runtimes.releases import config_generation


def opencode_uses_v1_config(version: str) -> bool:
    return config_generation("opencode", version) == "v1"
