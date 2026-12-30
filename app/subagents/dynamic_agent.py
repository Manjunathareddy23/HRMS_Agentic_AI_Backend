"""Dynamic Agent: runs any registry-defined agent using its stored instructions and allowed tools."""

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..agents.registry import AGENTS, active_instructions
from ..agents.runtime import Run
from ..agents.schemas import DynamicResult
from ..llm import gateway
from ..models import AgentRun, AgentTrigger
from ..privacy import mask_pii
from ..tools import TOOLS, ToolContext, invoke

log = logging.getLogger("hiredesk.dynamic_agent")


def find_matching_agents(db: Session, trigger_type: str, trigger_value: str) -> list[AgentTrigger]:
    return list(db.scalars(
        select(AgentTrigger).where(
            AgentTrigger.trigger_type == trigger_type,
            AgentTrigger.trigger_value.in_([trigger_value, "*"]),
            AgentTrigger.active.is_(True),
        )
    ))


def run_dynamic_agent(run: Run, agent_name: str, context: str) -> dict | None:
    """Execute a dynamically registered agent with LLM and its allowed tools."""
    db = run.db
    ticket = run.ticket

    if agent_name not in AGENTS:
        log.warning("Dynamic agent '%s' not in registry", agent_name)
        return None

    agent = AGENTS[agent_name]
    instructions, _version = active_instructions(db, agent_name)

    ticket_context = (
        f"Ticket: {ticket.number} - {mask_pii(ticket.title)}\n"
        f"Description: {mask_pii(ticket.description)}\n"
        f"Category: {ticket.category}, Priority: {ticket.priority}, Status: {ticket.status}\n"
        f"Requester: {ticket.requester.name}, Department: {ticket.requester.department}\n"
    )
    if context:
        ticket_context += f"Additional context: {context}\n"

    available_tools = [t for t in agent.tools if t in TOOLS]
    tools_desc = ""
    if available_tools:
        tools_desc = "\n\nAvailable tools:\n" + "\n".join(
            f"- {t}: {TOOLS[t].description}" for t in available_tools
        )

    messages = [
        {"role": "user", "content": f"{ticket_context}{tools_desc}\n\nProvide your analysis and any actions to take."}
    ]

    def offline():
        return {
            "analysis": f"Agent '{agent.title}' processed ticket {ticket.number}. "
                        f"Category: {ticket.category}. AI unavailable — using deterministic fallback.",
            "actions": [],
            "recommendation": "review",
        }

    try:
        result = run.llm(agent_name, messages, DynamicResult, offline,
                         workload=agent.workload, system=instructions)
        data: DynamicResult = result.data
        run.step(agent_name, "analyze",
                 f"{agent.title}: {data.analysis[:200]}",
                 output=data.model_dump(), llm=result)

        for action in data.actions:
            tool_name = action.get("tool")
            if tool_name and tool_name in available_tools:
                try:
                    args = action.get("args", {})
                    tool_output = invoke(ToolContext(db, ticket), agent.tools, tool_name, args)
                    run.step(agent_name, "tool_call",
                             f"Executed {tool_name}: {action.get('reason', '')}",
                             tool=tool_name, output=tool_output)
                except Exception as e:
                    run.step(agent_name, "tool_error",
                             f"Tool {tool_name} failed: {str(e)[:200]}",
                             status="failed", tool=tool_name, error=str(e)[:500])

        return data.model_dump()

    except (gateway.LLMUnavailable, gateway.OutputInvalid) as exc:
        fallback = offline()
        run.step(agent_name, "fallback",
                 f"{agent.title} used offline fallback: {str(exc)[:200]}",
                 status="failed", error=str(exc)[:500], output=fallback)
        return fallback


def run_triggered_agents(run: Run, trigger_type: str, trigger_value: str, context: str = "") -> list[dict]:
    """Find and run all custom agents matching a trigger."""
    db = run.db
    triggers = find_matching_agents(db, trigger_type, trigger_value)
    results = []
    for trigger in triggers:
        agent_name = trigger.agent
        if agent_name not in AGENTS:
            continue
        log.info("Running dynamic agent '%s' (trigger: %s=%s)", agent_name, trigger_type, trigger_value)
        result = run_dynamic_agent(run, agent_name, context)
        if result:
            results.append({"agent": agent_name, "result": result})
    return results
