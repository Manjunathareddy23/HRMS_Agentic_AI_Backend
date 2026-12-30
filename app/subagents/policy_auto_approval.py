"""Policy-based auto-approval: deterministic rules derived from approved policy documents.

When a sensitive action satisfies ALL policy conditions, the system creates an auto-approved
Approval record with full reasoning, executes the action, and closes the ticket — no human
in the loop. If ANY condition fails, the ticket falls back to the normal human approval path.

Rules are derived from the actual policy documents (not AI judgement):
- leave.md § Requesting leave: balance sufficient, <= 10 consecutive days, not contested/reopened
- payroll.md § Salary adjustments: "never confirmed by automated agents" → ALWAYS human
- Termination/bank_change: too risky for any auto-approval → ALWAYS human
"""

import logging

from ..agents.registry import title_of
from ..agents.runtime import Run
from ..agents.schemas import Triage
from ..models import Approval, AgentRun, utcnow
from ..notifications import notify_parties
from ..skills import SKILLS
from ..tickets import add_event, set_status
from ..tools import ToolContext, invoke
from ..tools.selector import select_tool
from .audit_override import verify_result
from .resolution_engine import explain_resolution, format_resolution

log = logging.getLogger("hiredesk.auto_approval")

# Actions that can NEVER be auto-approved, per policy or risk.
ALWAYS_HUMAN = {"salary_adjustment", "termination", "bank_change"}

# Maximum consecutive leave days auto-approvable (policy: >10 needs HR confirmation).
MAX_AUTO_LEAVE_DAYS = 10

# Minimum leave balance ratio: balance must be at least 2x the requested days.
MIN_BALANCE_RATIO = 2.0


def _check_leave_eligibility(run: Run, triage: Triage) -> tuple[bool, list[str], list[str]]:
    """Check deterministic policy rules for leave auto-approval.

    Returns (eligible, reasons_passed, reasons_failed).
    """
    passed, failed = [], []
    ticket = run.ticket
    employee = ticket.requester
    days = triage.leave_days

    if not days:
        failed.append("Leave days not specified in the request.")
        return False, passed, failed

    # Rule 1: Balance sufficient (from leave.md § Annual leave)
    if employee.leave_balance >= days:
        passed.append(f"Balance check: {employee.leave_balance:g} days available >= {days:g} requested.")
    else:
        failed.append(f"Insufficient balance: {employee.leave_balance:g} available < {days:g} requested.")

    # Rule 2: Not exceeding 10 consecutive days (from leave.md § Requesting leave)
    if days <= MAX_AUTO_LEAVE_DAYS:
        passed.append(f"Duration check: {days:g} days <= {MAX_AUTO_LEAVE_DAYS} day auto-approval limit "
                      f"(policy: >10 consecutive days requires HR confirmation).")
    else:
        failed.append(f"Duration too long: {days:g} days > {MAX_AUTO_LEAVE_DAYS} day limit — needs HR confirmation per policy.")

    # Rule 3: Sufficient buffer (balance must be >= 2x requested to auto-approve)
    if employee.leave_balance >= days * MIN_BALANCE_RATIO:
        passed.append(f"Buffer check: {employee.leave_balance:g} balance >= {days * MIN_BALANCE_RATIO:g} "
                      f"(2x safety margin for {days:g} days).")
    else:
        failed.append(f"Low balance buffer: {employee.leave_balance:g} < {days * MIN_BALANCE_RATIO:g} "
                      f"(needs 2x margin) — human review recommended.")

    # Rule 4: AI classification confidence high enough
    if triage.confidence >= 0.85:
        passed.append(f"Confidence check: {triage.confidence:.0%} >= 85% threshold.")
    else:
        failed.append(f"Low confidence: {triage.confidence:.0%} < 85% — human should verify intent.")

    # Rule 5: Not a reopened or contested ticket
    if not ticket.reopen_count and not ticket.contested:
        passed.append("Ticket is fresh (not reopened or contested).")
    else:
        failed.append("Ticket was reopened or contested — human must review.")

    # Rule 6: Request is for the employee themselves (not on behalf of someone else)
    own = ticket.subject_employee_id in (None, ticket.requester_id)
    if own:
        passed.append("Self-request: employee is requesting leave for themselves.")
    else:
        failed.append("Third-party request: leave is for another employee — human must approve.")

    eligible = len(failed) == 0
    return eligible, passed, failed


def can_auto_approve(run: Run, triage: Triage) -> tuple[bool, list[str], list[str]]:
    """Check if this action qualifies for policy-based auto-approval."""
    from ..config import get_settings
    if not get_settings().portkey_api_key:
        return False, [], ["Auto-approval requires a live AI model (currently in offline mode)."]

    action = triage.action

    if action in ALWAYS_HUMAN:
        return False, [], [f"Action '{action}' always requires human approval per policy."]

    if action == "leave_request":
        return _check_leave_eligibility(run, triage)

    return False, [], [f"No auto-approval rules defined for action '{action}'."]


def auto_approve_and_execute(run: Run, triage: Triage, reasons_passed: list[str]) -> AgentRun:
    """Create an auto-approved Approval record, execute the action, and resolve the ticket."""
    db, ticket = run.db, run.ticket
    action = triage.action
    skill = SKILLS["leave-update"]

    policy_reasoning = (
        "AUTO-APPROVED by policy rules (leave-policy § Requesting leave).\n\n"
        "All conditions satisfied:\n" + "\n".join(f"  ✓ {r}" for r in reasons_passed)
    )

    # Step 1: Log the policy evaluation
    run.step("approval_gatekeeper", "policy_evaluation",
             f"Policy auto-approval: all {len(reasons_passed)} rules passed for {action}.",
             status="ok", output={"eligible": True, "rules_passed": reasons_passed})

    # Step 2: Create the Approval record (so guard.py's check passes)
    approval = Approval(
        ticket_id=ticket.id, action_type=action, summary=policy_reasoning,
        payload={"leave_days": triage.leave_days, "auto_approved": True, "rules_passed": reasons_passed},
        requested_by=title_of("approval_gatekeeper"),
        approver_id=None, backup_approver_id=None,
        status="approved", decided_at=utcnow(),
        comment=f"Auto-approved by policy engine. {len(reasons_passed)} policy conditions verified.",
        run_id=run.row.id, expires_at=utcnow(),
    )
    db.add(approval)
    db.flush()

    run.step("approval_gatekeeper", "auto_approve",
             f"Created auto-approved Approval #{approval.id}: all policy conditions met.",
             tool="create_approval_request",
             output={"approval_id": approval.id, "auto_approved": True, "policy_basis": "leave-policy § Requesting leave"})

    # Step 3: Execute the tool (AI selects, guard.py sees the approved Approval record)
    def execute(_msg):
        context = (f"Ticket: {ticket.title}. {ticket.description}. "
                   f"Auto-approved action: {action}. Leave days: {triage.leave_days}.")
        choice = select_tool(run, "workflow_execution", context, skill.tools,
                             extra_context={"action": action, "leave_days": triage.leave_days})
        tool = choice.tool_name
        args = choice.arguments
        if triage.leave_days and "days" not in args:
            args["days"] = triage.leave_days
        run.check()
        output = invoke(ToolContext(db, ticket), skill.tools, tool, args, f"approval-{approval.id}")
        run.step("workflow_execution", "execute",
                 f"AI selected '{tool}': {choice.reasoning}. Executed auto-approved action.",
                 tool=tool, output=output)
        return output

    output = run.delegate(run.lead, "workflow_execution", "execute_approved_action",
                          {"approval_id": approval.id, "action": action, "leave_days": triage.leave_days},
                          execute, skill)

    # Step 4: Verify the result
    confirmed = bool(output.get("deducted_days"))
    run.delegate("workflow_execution", "audit_override", "verify_result",
                 {"tool": "update_leave_balance", "confirmed": confirmed}, verify_result(run), skill)

    # Step 5: Generate policy-cited resolution explanation
    summary = explain_resolution(run, action, output, approval_comment="Auto-approved by policy engine.")
    agent_name = title_of("approval_gatekeeper")
    ticket.resolution = format_resolution(
        action, summary,
        approved_by=f"{agent_name} (Automated Policy Engine)",
        decision="AUTO-APPROVED",
        employee_name=ticket.requester.name,
        ticket_number=ticket.number,
        policy_rules=reasons_passed,
        approval_comment="All policy conditions verified — no human intervention required.",
    )
    ticket.resolved_by_agent = True

    set_status(db, ticket, "resolved", agent=title_of("workflow_execution"),
               reason=f"Auto-approved by {agent_name}. {summary['outcome']}")

    # Step 6: Notify the employee
    add_event(db, ticket, "auto_approved",
              f"Your request has been reviewed and auto-approved by {agent_name}. "
              f"All {len(reasons_passed)} policy conditions were satisfied. {summary['outcome']}",
              agent=agent_name)
    notify_parties(db, ticket, "resolved",
                   f"Auto-approved by {agent_name}: {summary['outcome']}")

    run.checkpoint(next="done")
    return run.finish("completed", "completion")
