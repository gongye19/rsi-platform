"""Native files shared by the FDA rule and Skill optimization experiments."""

RULE = "project/AGENTS.md"
SKILL_NAME = "fda-report"
SKILL = f"project/.opencode/skills/{SKILL_NAME}/SKILL.md"
SKILL_INSTRUCTION = (
    f'Before doing any research, call the OpenCode skill tool with name "{SKILL_NAME}". '
    "Use the loaded Skill while completing the requested report."
)


def files_for(benchmark):
    if benchmark == "dataclaw":
        return {RULE: "Use the task's local tools to verify the answer and follow the submission format.\n"}
    return {
        RULE: "Use the task's local data tools to verify the report and follow the submission format.\n",
        SKILL: (
            "---\n"
            f"name: {SKILL_NAME}\n"
            "description: Research and write evidence-based FDA Benchmark reports using the local data tools.\n"
            "---\n"
            "Use the local SQL and document tools to corroborate the report. Cite the evidence for substantive claims.\n"
        ),
    }
