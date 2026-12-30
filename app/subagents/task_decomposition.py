"""Task Decomposition Agent: splits a multi-department request into subtasks of one case."""

from concurrent.futures import ThreadPoolExecutor

from .. import tickets
from ..agents.registry import title_of
from ..agents.runtime import Run
from ..agents.schemas import DEPARTMENT_PLANS, SubtaskPlan, Triage
from ..models import AgentRun
from ..orchestrators.routing import orchestrators_for
from ..privacy import mask_pii
from ..skills import SKILLS
from ..tools import ToolContext, invoke
from .audit_override import handover_and_finish
from .resilience_state import resolve_priority_conflict


def decompose(run: Run, departments: list[str], triage: Triage) -> AgentRun:
    db, ticket, skill = run.db, run.ticket, SKILLS["case-decomposition"]
    owners = {d: orchestrators_for([d])[0] for d in departments}
    calls = {}
    for department in departments:
        title, days = DEPARTMENT_PLANS[department]
        offline = lambda title=title, days=days: {"title": title, "priority": triage.priority, "due_in_days": days}  # noqa: E731
        calls[department] = run.llm_call(
            "task_decomposition",
            [{"role": "user", "content": f"Plan the {department} subtask for: {mask_pii(ticket.description)}"}],
            SubtaskPlan, offline, skill=skill)
    # Sent only once every call is allowed, so a halt or limit cannot leave a request unanswered.
    requests = {
        d: run.send(owners[d], "task_decomposition", "plan_subtask",
                    {"department": d, "priority": triage.priority, "request": ticket.description}, skill)[0]
        for d in departments
    }
    results, failure = {}, None
    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        for department, future in {d: pool.submit(call) for d, call in calls.items()}.items():
            try:
                results[department] = future.result()
                run.reply(requests[department], results[department].data.model_dump())
            except Exception as exc:  # every request still gets a reply before the failure surfaces
                run.reply(requests[department], status="failed", error=str(exc)[:500])
                failure = failure or exc
    if failure:
        raise failure

    plans = {d: r.data for d, r in results.items()}
    rank = tickets.PRIORITIES.index
    top = max((p.priority for p in plans.values()), key=rank)
    if len({p.priority for p in plans.values()}) > 1:
        resolve_priority_conflict(run, {d: p.priority for d, p in plans.items()}, top)
    ctx = ToolContext(db, ticket, run.dry)

    def create(msg):
        run.check()
        output = invoke(ctx, skill.tools, "create_subtask", msg.model_dump(), msg.department)
        run.step("task_decomposition", "create_subtask", f"{msg.department} workstream in the same case.",
                 tool="create_subtask", output=output, llm=results[msg.department], status="planned" if run.dry else "ok")
        return output | ({"reply_status": "planned"} if run.dry else {})

    created = [
        run.delegate(owners[department], "task_decomposition", "create_subtask",
                     {"title": plan.title, "department": department, "priority": top, "due_in_days": plan.due_in_days},
                     create, skill)
        for department, plan in plans.items()
    ]
    if not run.dry:
        tickets.set_status(db, ticket, "in_progress", agent=title_of("task_decomposition"))
    run.step("task_decomposition", "merge", f"Merged {len(created)} workstreams into one case.", output={"tasks": len(created)})
    return handover_and_finish(
        run, "Humans complete the subtasks.",
        f"Your request involves {', '.join(departments)}. It is being handled as one case with {len(created)} tasks.")
