"""Resilience & State Agent: limits, partial failures and conflicting outputs."""

from ..agents.runtime import Run
from ..llm.errors import ErrorSeverity
from ..llm.gateway import LLMUnavailable
from ..models import AgentRun
from .audit_override import hand_over


def stop_at_limit(run: Run, exc: Exception) -> AgentRun:
    run.step("resilience_state", "limit", str(exc), status="failed", error=str(exc))
    hand_over(run, "A limit was reached, so a person will take this forward.")
    return run.finish("failed", "limit_exhausted")


def recover(run: Run, exc: Exception) -> AgentRun:
    structured = getattr(exc, "structured", None)
    error_detail = str(exc)[:500]
    reasoning = "A step failed. Completed steps are checkpointed, so resuming will not repeat them."
    if structured:
        reasoning = (f"[{structured.code}] {structured.message} "
                     f"(severity: {structured.severity.value}). {reasoning}")
        if structured.severity == ErrorSeverity.BILLING:
            error_detail = f"[{structured.code}] {structured.resolution_hint} Escalating to admin."
        elif structured.severity == ErrorSeverity.AUTH:
            error_detail = f"[{structured.code}] {structured.resolution_hint} Escalating to admin."
    if isinstance(exc, LLMUnavailable) and structured and structured.severity in (ErrorSeverity.BILLING, ErrorSeverity.AUTH):
        escalation_target = structured.escalation_target or "admin"
        run.step("resilience_state", "recover", reasoning, status="escalated",
                 error=error_detail,
                 output={"escalation_target": escalation_target, "error_code": structured.code,
                         "severity": structured.severity.value, "resolution_hint": structured.resolution_hint})
    else:
        retry_info = getattr(exc, "structured", None)
        output = {}
        if retry_info:
            output = {"error_code": retry_info.code, "severity": retry_info.severity.value,
                      "resolution_hint": retry_info.resolution_hint}
        run.step("resilience_state", "recover", reasoning, status="failed", error=error_detail, output=output or None)
    hand_over(run, "Something went wrong on our side. Your request is saved and a person will continue it; "
                   "you don't need to resubmit.")
    return run.finish("failed", "failure")


def resolve_priority_conflict(run: Run, proposed: dict[str, str], highest: str) -> None:
    def resolve(msg):
        run.step("resilience_state", "resolve_conflict",
                 f"Departments proposed different priorities; using the highest ({highest}).", output=msg.proposed)
        return {"priority": highest}

    run.delegate(run.lead, "resilience_state", "resolve_conflict", {"proposed": proposed}, resolve)
