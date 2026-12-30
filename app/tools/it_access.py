"""IT access tools: account provisioning and password reset."""

from pydantic import BaseModel, Field

from ..security import can
from .base import NoArgs, Tool, ToolError


class ProvisionArgs(BaseModel):
    model_config = {"extra": "forbid"}
    system: str = Field(pattern="^(email|hris|laptop)$")


def _provision(ctx, args):
    requester = ctx.ticket.requester
    if not (can(requester, "tickets:manage") or requester.role == "manager"):
        raise ToolError("Only a manager or HR can request account provisioning.")
    return {"system": args.system, "status": "provisioned", "reference": f"PRV-{ctx.ticket.id:05d}-{args.system}"}


def _password_reset(ctx, _args):
    return {"status": "sent", "channel": "registered work email", "expires_minutes": 30}


PROVISION_ACCOUNT = Tool("provision_account", "Provision one system for a new joiner", True, ProvisionArgs, _provision)
SEND_PASSWORD_RESET = Tool("send_password_reset", "Email a one-time password reset link", True, NoArgs, _password_reset)
