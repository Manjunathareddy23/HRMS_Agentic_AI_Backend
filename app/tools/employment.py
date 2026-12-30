"""Employment lifecycle tools: letters and offboarding."""

from ..models import Task
from .base import NoArgs, Tool


def _letter(ctx, _args):
    user = ctx.ticket.requester
    return {"letter": (
        f"To whom it may concern,\n\nThis confirms that {user.name} is employed with HireDesk Ltd in the "
        f"{user.department} department, based in {user.country}.\n\nThis letter is issued at the employee's request "
        f"and makes no statement about compensation.\n\nPeople Operations · Reference {ctx.ticket.number}")}


def _offboarding(ctx, _args):
    for title, dept in (("Revoke system access", "IT"), ("Prepare final settlement", "Payroll"), ("Exit interview", "HR Operations")):
        ctx.db.add(Task(ticket_id=ctx.ticket.id, project_id=ctx.ticket.project_id, title=f"{title} ({dept})",
                        type="offboarding", priority="high"))
    return {"tasks_created": 3}


GENERATE_EMPLOYMENT_LETTER = Tool("generate_employment_letter", "Issue a standard employment letter", True, NoArgs, _letter)
START_OFFBOARDING = Tool("start_offboarding", "Create offboarding tasks for an approved exit", True, NoArgs, _offboarding,
                         approval="termination")
