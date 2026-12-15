"""Shared semantic groups for the exact native runtime catalogs."""

GROUPS = {
    "instructions": "指令与规则",
    "skills_references": "Skill 与参考资料",
    "tools_connections": "工具与外部连接",
    "workflows_subagents": "工作流与子 Agent",
    "lifecycle_extensions": "生命周期扩展",
    "context_session_memory": "上下文、会话与记忆",
    "permissions_execution": "模型、权限与执行控制",
}

_COMPONENTS = {
    "instructions": ("instructions_rules", "system_prompt", "system-prompt.personaPrefix"),
    "skills_references": ("skills", "reference_sources"),
    "tools_connections": ("tool_description", "tool_parameter_description", "custom_tools",
                          "mcp_servers", "tool_executor", "tool_registry"),
    "workflows_subagents": ("agent_definitions", "commands", "agent_loop", "subagent", "workflow", "agent_preset",
                            "execution_policy"),
    "lifecycle_extensions": ("plugin_tool_system", "bundle_sources", "bundle_composition", "hooks", "experimental_policies"),
    "context_session_memory": ("context_management", "session_persistence", "session_resume", "memory"),
    "permissions_execution": ("permissions", "tool_availability", "execution_environment"),
}
COMPONENT_GROUP = {component: group for group, components in _COMPONENTS.items() for component in components}


def group_catalog(components):
    by_group = {group: [] for group in GROUPS}
    for component in sorted(set(components)):
        by_group[COMPONENT_GROUP[component]].append(component)
    return {group: {"label": label, "components": by_group[group]} for group, label in GROUPS.items()}
