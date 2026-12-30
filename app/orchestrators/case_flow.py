"""The case flow run by the orchestrators: which subagent acts next, with deterministic gates between steps."""

from sqlalchemy.orm import Session

from .. import alerts, tickets
from ..agents.registry import title_of
from ..agents.runtime import Halted, LimitExceeded, Run
from ..llm import gateway
from ..models import AgentRun, Ticket, User
from ..skills import SKILLS
from ..subagents.approval_gatekeeper import request_approval
from ..subagents.audit_override import block_injection, handover_and_finish, record_halt
from ..subagents.dynamic_agent import run_triggered_agents
from ..subagents.autonomous_resolution import resolve_routine
from ..subagents.intake_triage import triage_ticket
from ..subagents.policy_auto_approval import can_auto_approve, auto_approve_and_execute
from ..subagents.policy_compliance import answer_ticket
from ..subagents.resilience_state import recover, stop_at_limit
from ..subagents.task_decomposition import decompose
from ..subagents.workflow_execution import execute_approved, onboard
from ..tickets import CATEGORIES
from ..tools import ToolError
from .routing import orchestrators_for

SENSITIVE = {"salary_adjustment", "termination", "bank_change", "leave_request"}


def run_case(db: Session, ticket: Ticket, actor: User | None = None, mode: str = "live",
             existing: AgentRun | None = None, lane: str | None = None) -> AgentRun:
    run = Run(db, ticket, actor, mode, existing, lane)
    try:
        if not run.dry and ticket.automation_halted:
            raise Halted
        if existing and existing.checkpoint.get("next") == "execute":
            result = execute_approved(run)
        else:
            result = _orchestrate(run)
    except Halted:
        result = record_halt(run)
    except LimitExceeded as exc:
        result = stop_at_limit(run, exc)
    except (gateway.LLMUnavailable, gateway.OutputInvalid, ToolError) as exc:
        result = recover(run, exc)
    if mode == "live":
        alerts.evaluate(db)
    return result


def _orchestrate(run: Run) -> AgentRun:
    db, ticket = run.db, run.ticket
    intake = triage_ticket(run)
    triage = intake.triage
    run.checkpoint(triage=triage.model_dump())

    locked = ticket.locked_fields.split(",")
    category = ticket.category if "category" in locked else triage.category
    departments = list(dict.fromkeys([*CATEGORIES[category][1], *(triage.departments if category == triage.category else [])]))
    run.row.ticket_type = category
    if not run.dry:
        ticket.intent, ticket.language = triage.intent, intake.language
        tickets.apply_classification(db, ticket, category, None if "priority" in locked else triage.priority,
                                     departments, agent=title_of("intake_triage"))
        if ticket.status == "new":
            tickets.set_status(db, ticket, "triaged", agent=title_of("intake_triage"))

    leads = orchestrators_for(departments)
    run.lead = leads[0]
    run.checkpoint(lead=run.lead)
    run.row.orchestrator = " + ".join(title_of(a) for a in leads)
    run.delegate("intake_triage", run.lead, "take_case", triage.model_dump(),
                 lambda _: {"owner": title_of(run.lead), "departments": departments},
                 SKILLS["ticket-triage"])
    if len(leads) == 2:
        theirs = [d for d in departments if orchestrators_for([d])[0] == leads[1]]
        run.delegate(leads[0], leads[1], "coordinate", {"departments": theirs}, lambda m: {"accepted": m.departments})
    run.step(leads[0], "plan",
             "Both orchestrators coordinate this single case because it spans HR and Payroll/Finance."
             if len(leads) == 2 else f"{title_of(leads[0])} owns this case.",
             output={"departments": departments, "owners": [title_of(a) for a in leads]})
    if not run.dry and not ticket.assignee_id and (assignee := tickets.pick_assignee(db, ticket)):
        tickets.assign(db, ticket, assignee, agent=title_of(leads[0]))

    if intake.injected:
        return block_injection(run)
    if intake.degraded:
        return handover_and_finish(run, "Reduced mode.", "Automated help is paused; a person will handle your request.")
    if intake.ambiguous or triage.confidence < 0.55:
        return handover_and_finish(run, "Ambiguous language or low confidence.", "A person will confirm what you need.")

    run_triggered_agents(run, "on_category", category, f"Triage: {triage.model_dump()}")

    action = triage.action
    run_triggered_agents(run, "on_action", action, f"Action: {action}, Category: {category}")

    if action in SENSITIVE:
        eligible, passed, failed = can_auto_approve(run, triage)
        if eligible and not run.dry:
            run.step(run.lead, "policy_check",
                     f"All {len(passed)} policy rules satisfied — auto-approving.",
                     output={"auto_eligible": True, "rules_passed": passed})
            return auto_approve_and_execute(run, triage, passed)
        if failed:
            run.step(run.lead, "policy_check",
                     f"Auto-approval not eligible: {failed[0]} Routing to human approval.",
                     output={"auto_eligible": False, "rules_failed": failed, "rules_passed": passed})
        return request_approval(run, triage)
    if action == "decompose":
        return decompose(run, departments, triage)
    if action in ("letter", "password_reset"):
        own = ticket.subject_employee_id in (None, ticket.requester_id)
        if triage.confidence >= 0.8 and own and not ticket.reopen_count and not ticket.contested:
            return resolve_routine(run, action)
        return handover_and_finish(run, "Outside autonomous limits.", "A person will complete this request.")
    if action == "onboarding":
        return onboard(run)
    if action == "answer":
        return answer_ticket(run)
    return handover_and_finish(run, "This request needs human judgement.", "An HR officer will review your request.")
