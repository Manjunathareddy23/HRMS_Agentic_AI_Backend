"""Resolution Engine: AI-driven policy reasoning for approvals and closures.

Provides three capabilities:
1. recommend_for_approval — checks policies and gives the approver a reasoned recommendation
2. explain_resolution — generates a post-action explanation citing policies
3. format_resolution — builds a professional, human-readable resolution document
"""

from datetime import datetime

from ..agents.registry import title_of
from ..agents.runtime import Run
from ..agents.schemas import ApprovalRecommendation, ResolutionSummary
from ..mcp_server import call_tool
from ..models import utcnow
from ..privacy import mask_pii
from ..skills import SKILLS
from ..tools import ToolError

ACTION_LABELS = {
    "leave_request": "Leave Request",
    "salary_adjustment": "Salary Adjustment",
    "termination": "Termination / Offboarding",
    "bank_change": "Bank Details Change",
    "letter": "Employment Letter",
    "password_reset": "Password Reset",
    "onboarding": "New Employee Onboarding",
    "decompose": "Multi-Department Request",
}


def _search_policies(run: Run, query: str) -> list[dict]:
    user_id = run.ticket.requester_id if run.ticket else run.actor.id
    try:
        return call_tool(run.db, user_id, "search_policies", {"query": query[:500]})["results"]
    except Exception:
        return []


def recommend_for_approval(run: Run, action: str, intent: str, extra: dict | None = None) -> dict:
    """Ask the policy agent to recommend approve/reject/review with reasoning."""
    ticket = run.ticket
    query = f"{action} request: {intent}. Employee: {ticket.requester.name}."
    if action == "leave_request" and extra and extra.get("leave_days"):
        query += f" Requesting {extra['leave_days']} days. Balance: {ticket.requester.leave_balance}."

    chunks = _search_policies(run, query)
    run.step("policy_compliance", "policy_lookup",
             f"Searched policies for '{action}' guidance: {len(chunks)} excerpt(s) found.",
             tool="search_policies",
             output={"sources": [f"{c['policy_key']} § {c['section']}" for c in chunks]})

    context = [f"[{c['policy_key']} § {c['section']}] {c['text']}" for c in chunks]

    question = (
        f"Action: {action}. Employee: {ticket.requester.name}, Department: {ticket.requester.department}. "
        f"Request: {mask_pii(intent)}."
    )
    if action == "leave_request" and extra:
        question += f" Days requested: {extra.get('leave_days')}. Current balance: {ticket.requester.leave_balance}."
    if action == "salary_adjustment":
        question += f" Details: {mask_pii(ticket.description[:300])}."

    def offline():
        if not chunks:
            return {"recommendation": "review", "reasoning": "No policy documents found for this action type. Human judgement required.",
                    "policy_references": [], "conditions": ["No applicable policy found — manual review needed."]}
        return {"recommendation": "review", "reasoning": f"Policy found but AI unavailable. Excerpts from: "
                + ", ".join(f"{c['policy_key']} § {c['section']}" for c in chunks[:3]),
                "policy_references": [{"policy_key": c["policy_key"], "section": c["section"]} for c in chunks[:2]],
                "conditions": ["AI recommendation unavailable — please review the cited policy sections manually."]}

    skill = SKILLS["approval-recommendation"]
    result = run.llm("policy_compliance", [{"role": "user", "content": question}],
                     ApprovalRecommendation, offline, context=context, workload="policy", skill=skill)
    rec: ApprovalRecommendation = result.data
    run.step("policy_compliance", "approval_recommendation",
             f"Policy recommendation: {rec.recommendation.upper()}. {rec.reasoning[:200]}",
             status="ok", output=rec.model_dump(), llm=result)
    return rec.model_dump()


def explain_resolution(run: Run, action: str, tool_output: dict, approval_comment: str | None = None) -> dict:
    """Generate a policy-cited explanation of what was done and why."""
    ticket = run.ticket
    query = f"Completed {action} for {ticket.requester.name}: {ticket.title}"
    chunks = _search_policies(run, query)
    context = [f"[{c['policy_key']} § {c['section']}] {c['text']}" for c in chunks]

    prompt = (
        f"Action completed: {action}. Employee: {ticket.requester.name}. "
        f"Original request: {mask_pii(ticket.title)}. "
        f"Tool result: {str(tool_output)[:500]}."
    )
    if approval_comment:
        prompt += f" Approver comment: {mask_pii(approval_comment)[:200]}."

    def offline():
        if action == "leave_request":
            days = tool_output.get("deducted_days", "?")
            bal = tool_output.get("balance_days", "?")
            return {"explanation": f"Leave of {days} day(s) approved and deducted. Remaining balance: {bal} day(s).",
                    "actions_taken": [f"Deducted {days} leave day(s) from balance"],
                    "policy_basis": [{"policy_key": "leave-policy", "section": "Annual leave"},
                                     {"policy_key": "leave-policy", "section": "Requesting leave"}],
                    "outcome": f"Leave granted. {bal} day(s) remaining."}
        if action == "letter":
            return {"explanation": "Employment verification letter generated and attached to the ticket.",
                    "actions_taken": ["Generated standard employment verification letter"],
                    "policy_basis": [], "outcome": "Letter generated successfully."}
        if action == "password_reset":
            return {"explanation": "Password reset link sent to the employee's registered email address.",
                    "actions_taken": ["Sent password reset link via email"],
                    "policy_basis": [], "outcome": "Password reset link sent."}
        if action == "onboarding":
            systems = tool_output.get("systems", [])
            return {"explanation": f"New employee onboarding completed. Provisioned: {', '.join(systems)}.",
                    "actions_taken": [f"Provisioned {s} account" for s in systems],
                    "policy_basis": [], "outcome": f"Onboarding complete — {len(systems)} system(s) provisioned."}
        return {"explanation": f"Action '{action}' completed successfully.",
                "actions_taken": [f"Executed {action}"], "policy_basis": [],
                "outcome": f"{action.replace('_', ' ').capitalize()} processed."}

    skill = SKILLS["resolution-summary"]
    result = run.llm("policy_compliance", [{"role": "user", "content": prompt}],
                     ResolutionSummary, offline, context=context, workload="policy", skill=skill)
    summary: ResolutionSummary = result.data
    run.step("policy_compliance", "resolution_explanation",
             f"Generated resolution explanation: {summary.outcome}",
             status="ok", output=summary.model_dump(), llm=result)
    return summary.model_dump()


def format_resolution(action: str, summary: dict, *,
                      approved_by: str, decision: str = "APPROVED",
                      employee_name: str, ticket_number: str,
                      policy_rules: list[str] | None = None,
                      approval_comment: str | None = None) -> str:
    """Build a professional, human-readable resolution document."""
    now = utcnow().strftime("%B %d, %Y at %I:%M %p UTC")
    action_label = ACTION_LABELS.get(action, action.replace("_", " ").title())
    lines = [
        f"RESOLUTION SUMMARY",
        f"{'=' * 50}",
        f"",
        f"Ticket:      {ticket_number}",
        f"Request:     {action_label}",
        f"Employee:    {employee_name}",
        f"Decision:    {decision}",
        f"Decided by:  {approved_by}",
        f"Date:        {now}",
    ]
    if approval_comment:
        lines.append(f"Comment:     {approval_comment}")

    if policy_rules:
        lines += ["", "POLICY VERIFICATION", "-" * 50]
        for rule in policy_rules:
            lines.append(f"  [PASS] {rule}")

    actions_taken = summary.get("actions_taken", [])
    if actions_taken:
        lines += ["", "ACTIONS TAKEN", "-" * 50]
        for i, act in enumerate(actions_taken, 1):
            lines.append(f"  {i}. {act}")

    citations = summary.get("policy_basis", [])
    if citations:
        lines += ["", "POLICY BASIS", "-" * 50]
        for c in citations:
            key = c.get("policy_key", "")
            section = c.get("section", "")
            lines.append(f"  - {key} >> {section}")

    explanation = summary.get("explanation", "")
    if explanation:
        lines += ["", "DETAILED EXPLANATION", "-" * 50, f"  {explanation}"]

    outcome = summary.get("outcome", "")
    if outcome:
        lines += ["", "OUTCOME", "-" * 50, f"  {outcome}"]

    lines += ["", "=" * 50,
              f"This resolution was processed by HireDesk AI Agent System.",
              f"Agent: {approved_by}"]

    return "\n".join(lines)
