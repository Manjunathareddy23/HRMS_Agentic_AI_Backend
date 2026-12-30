"""Agent-to-agent messages: typed requests and replies, routed by an allowlist enforced outside the model.

A message carries information only. It never grants a permission or counts as an approval: tools.check()
still reads the approval record and the agent's own tool list.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..tools import SubtaskArgs, ToolError
from .registry import AGENTS, ORCHESTRATORS
from .schemas import Action, Triage


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Coordinate(_Payload):
    departments: list[str] = Field(min_length=1)


class ApprovalRequest(_Payload):
    action: Action
    intent: str = Field(max_length=200)
    leave_days: float | None = None


class ApprovedAction(_Payload):
    approval_id: int
    action: Action
    leave_days: float | None = None


class NoPayload(_Payload):
    pass


class PlanSubtask(_Payload):
    department: str
    priority: str
    request: str


class Priorities(_Payload):
    proposed: dict[str, str] = Field(min_length=1)


class Routine(_Payload):
    action: Literal["letter", "password_reset"]


class Verify(_Payload):
    tool: str
    confirmed: bool


class Question(_Payload):
    question: str = Field(min_length=1)


class Handover(_Payload):
    reason: str
    message: str


# task -> (agents that may receive it, payload contract)
CONTRACTS: dict[str, tuple[tuple[str, ...], type[BaseModel]]] = {
    "take_case": (ORCHESTRATORS, Triage),
    "coordinate": (ORCHESTRATORS, Coordinate),
    "request_approval": (("approval_gatekeeper",), ApprovalRequest),
    "execute_approved_action": (("workflow_execution",), ApprovedAction),
    "onboard": (("workflow_execution",), NoPayload),
    "plan_subtask": (("task_decomposition",), PlanSubtask),
    "create_subtask": (("task_decomposition",), SubtaskArgs),
    "resolve_conflict": (("resilience_state",), Priorities),
    "resolve_routine": (("autonomous_resolution",), Routine),
    "verify_result": (("audit_override",), Verify),
    "answer_question": (("policy_compliance",), Question),
    "handover": (("audit_override",), Handover),
}


class MessageRejected(ToolError):
    pass


def validate(sender: str, recipient: str, task: str, payload: dict) -> BaseModel:
    if sender not in AGENTS or recipient not in AGENTS[sender].delegates_to:
        raise MessageRejected(f"'{sender}' is not permitted to delegate to '{recipient}'.")
    recipients, contract = CONTRACTS.get(task, ((), None))
    if recipient not in recipients:
        raise MessageRejected(f"'{recipient}' does not accept the task '{task}'.")
    try:
        return contract.model_validate(payload)
    except ValidationError as exc:
        error = exc.errors()[0]
        field = ".".join(map(str, error["loc"]))
        raise MessageRejected(f"Invalid message for '{task}': {field} {error['msg']}") from exc
