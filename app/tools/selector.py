"""AI-driven tool selection: the agent reasons about which tool to call from its allowed list.

Instead of hardcoded if/else logic, the LLM receives tool descriptions and chooses the right one
based on the request context. guard.py still enforces all safety checks after selection.
"""

from pydantic import BaseModel, Field

from ..agents.runtime import Run
from ..tools.registry import TOOLS


class ToolChoice(BaseModel):
    """The LLM's structured output when selecting a tool."""
    tool_name: str = Field(description="The name of the tool to invoke, chosen from the available tools list.")
    reasoning: str = Field(max_length=300, description="One sentence explaining why this tool is the right choice.")
    arguments: dict = Field(default_factory=dict, description="The arguments to pass to the chosen tool, matching its schema.")


def build_tool_descriptions(allowed_tools: tuple[str, ...]) -> str:
    """Build a human-readable description of available tools for the LLM prompt."""
    lines = []
    for name in allowed_tools:
        tool = TOOLS.get(name)
        if not tool:
            continue
        schema_fields = []
        if tool.params.__fields__:
            for field_name, field_info in tool.params.__fields__.items():
                field_type = field_info.annotation.__name__ if hasattr(field_info.annotation, '__name__') else str(field_info.annotation)
                schema_fields.append(f"    - {field_name}: {field_type}")
        permission = "requires human approval" if tool.approval else ("writes data" if tool.write else "read-only")
        lines.append(f"- **{name}** ({permission}): {tool.description}")
        if schema_fields:
            lines.append("  Arguments:")
            lines.extend(schema_fields)
        else:
            lines.append("  Arguments: none")
    return "\n".join(lines)


def select_tool(run: Run, agent: str, context: str, allowed_tools: tuple[str, ...],
                extra_context: dict | None = None) -> ToolChoice:
    """Ask the LLM to choose the right tool from the agent's allowed list.

    Returns a ToolChoice with the selected tool name, reasoning, and arguments.
    The caller still runs the tool through guard.py for safety checks.
    """
    tool_descriptions = build_tool_descriptions(allowed_tools)
    system_addition = (
        f"\n\nYou must select exactly ONE tool to use from this list:\n{tool_descriptions}\n\n"
        "Choose the tool that best matches the request. Return the tool_name, your reasoning, and the arguments."
    )

    prompt_messages = [{"role": "user", "content": context}]

    def offline() -> dict:
        return _deterministic_selection(context, allowed_tools, extra_context)

    result = run.llm(agent, prompt_messages, ToolChoice, offline,
                     context=[system_addition], workload="orchestration")
    choice: ToolChoice = result.data

    run.step(agent, "select_tool",
             f"AI selected tool '{choice.tool_name}': {choice.reasoning}",
             tool=choice.tool_name, llm=result,
             output={"selected_tool": choice.tool_name, "reasoning": choice.reasoning,
                     "available_tools": list(allowed_tools)})
    return choice


def _deterministic_selection(context: str, allowed_tools: tuple[str, ...],
                             extra_context: dict | None = None) -> dict:
    """Fallback: deterministic tool selection when AI is unavailable."""
    text = context.lower()
    action = (extra_context or {}).get("action", "")

    priority_map = {
        "generate_employment_letter": ["letter", "employment", "verification", "experience", "noc"],
        "send_password_reset": ["password", "reset", "locked", "login", "forgot"],
        "update_leave_balance": ["leave", "deduct", "balance", "days off", "vacation"],
        "record_payroll_adjustment": ["salary", "payroll", "pay", "compensation", "adjustment", "raise"],
        "start_offboarding": ["offboard", "terminat", "resign", "exit", "last day"],
        "provision_account": ["provision", "onboard", "new joiner", "account", "email", "laptop", "hris"],
        "search_policies": ["policy", "rule", "handbook", "guideline", "allowed", "limit"],
        "get_leave_balance": ["balance", "how many days", "leave left", "remaining"],
        "create_subtask": ["subtask", "split", "decompose", "department"],
        "create_approval_request": ["approve", "approval", "sensitive", "permission"],
    }

    if action in ("letter",) and "generate_employment_letter" in allowed_tools:
        return {"tool_name": "generate_employment_letter", "reasoning": "Action is letter generation.", "arguments": {}}
    if action in ("password_reset",) and "send_password_reset" in allowed_tools:
        return {"tool_name": "send_password_reset", "reasoning": "Action is password reset.", "arguments": {}}
    if action in ("leave_request",) and "update_leave_balance" in allowed_tools:
        days = (extra_context or {}).get("leave_days")
        args = {"days": days} if days else {}
        return {"tool_name": "update_leave_balance", "reasoning": "Action is leave balance update.", "arguments": args}
    if action in ("salary_adjustment",) and "record_payroll_adjustment" in allowed_tools:
        return {"tool_name": "record_payroll_adjustment", "reasoning": "Action is payroll adjustment.", "arguments": {}}
    if action in ("termination",) and "start_offboarding" in allowed_tools:
        return {"tool_name": "start_offboarding", "reasoning": "Action is offboarding.", "arguments": {}}

    best_tool, best_score = allowed_tools[0], 0
    for tool_name, keywords in priority_map.items():
        if tool_name not in allowed_tools:
            continue
        score = sum(1 for kw in keywords if kw in text)
        if score > best_score:
            best_tool, best_score = tool_name, score

    return {"tool_name": best_tool, "reasoning": f"Best keyword match from {len(allowed_tools)} available tools.",
            "arguments": {}}
