"""Leave balance tools."""

from pydantic import BaseModel, Field

from ..models import User
from .base import NoArgs, Tool, ToolError


class LeaveArgs(BaseModel):
    model_config = {"extra": "forbid"}
    days: float = Field(gt=0, le=130)


def _leave_balance(ctx, _args):
    return {"balance_days": ctx.ticket.requester.leave_balance}


def _update_leave(ctx, args):
    user = ctx.db.get(User, ctx.ticket.requester_id, with_for_update=True)
    if user.leave_balance < args.days:
        raise ToolError(f"Not enough leave: {user.leave_balance:g} days left, {args.days:g} requested.")
    user.leave_balance -= args.days
    return {"deducted_days": args.days, "balance_days": user.leave_balance}


GET_LEAVE_BALANCE = Tool("get_leave_balance", "Read the requester's leave balance", False, NoArgs, _leave_balance)
UPDATE_LEAVE_BALANCE = Tool("update_leave_balance", "Deduct approved leave", True, LeaveArgs, _update_leave,
                            approval="leave_request")
