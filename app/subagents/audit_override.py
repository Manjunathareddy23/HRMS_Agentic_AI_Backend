"""Audit & Override Agent: records where automation stops and hands the case to a person."""

from .. import tickets
from ..agents.registry import title_of
from ..agents.runtime import Run
from ..models import AgentRun
from ..notifications import notify_parties
from ..tickets import add_event


def hand_over(run: Run, message: str) -> None:
    ticket, db = run.ticket, run.db
    run.row.working_mode = "assisted"
    if run.dry:
        return
    if not ticket.assignee_id and (assignee := tickets.pick_assignee(db, ticket)):
        tickets.assign(db, ticket, assignee, agent=title_of("audit_override"))
    if ticket.status == "new":
        tickets.set_status(db, ticket, "triaged", agent=title_of("intake_triage"))
    add_event(db, ticket, "handed over", message, agent=title_of("audit_override"))
    notify_parties(db, ticket, "handover", message)
    db.commit()


def handover_and_finish(run: Run, reason: str, message: str) -> AgentRun:
    def take_over(_message):
        run.step("audit_override", "handover", reason, status="ok", output={"message": message})
        hand_over(run, message)
        return {"handed_to": "human"}

    run.delegate(run.lead, "audit_override", "handover", {"reason": reason, "message": message}, take_over)
    return run.finish("completed", "handover")


def record_halt(run: Run) -> AgentRun:
    run.step("audit_override", "halt", "A person halted automation; stopping immediately.", status="halted")
    return run.finish("halted", "halted_by_human")


def block_injection(run: Run) -> AgentRun:
    run.step("audit_override", "guardrail", "Instruction-like text in untrusted input. No autonomous action is allowed.",
             status="denied")
    return handover_and_finish(run, "Possible prompt injection.", "A person will review your request.")


def verify_result(run: Run):
    """Handler for a "verify_result" message."""
    def verify(msg):
        run.step("audit_override", "verify", "Checked the result is complete and authorised before closing.",
                 status="ok" if msg.confirmed else "failed", output={"confirmed": msg.confirmed})
        return {"confirmed": msg.confirmed, "reply_status": "completed" if msg.confirmed else "failed"}

    return verify
