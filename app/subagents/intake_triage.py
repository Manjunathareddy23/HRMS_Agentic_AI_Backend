"""Intake & Triage Agent: screens the incoming text and classifies the ticket."""

from dataclasses import dataclass

from .. import tickets
from ..agents.runtime import Run
from ..agents.schemas import Triage, classify
from ..config import get_settings
from ..llm import gateway
from ..privacy import detect_language, looks_like_injection, mask_pii
from ..skills import SKILLS


@dataclass
class Intake:
    triage: Triage
    language: str
    ambiguous: bool
    injected: bool
    degraded: bool


def triage_ticket(run: Run) -> Intake:
    db, ticket = run.db, run.ticket
    evidence = tickets.attachment_text(db, ticket, get_settings().upload_dir)
    injected = looks_like_injection(f"{ticket.title}\n{ticket.description}\n{evidence}")
    language, ambiguous = detect_language(ticket.description)
    offline = lambda: classify(ticket.title, ticket.description)  # noqa: E731
    degraded = False
    try:
        result = run.llm("intake_triage", [{"role": "user", "content": f"<ticket>\n{mask_pii(ticket.title)}\n"
                                            f"{mask_pii(ticket.description)}\n</ticket>"}], Triage, offline,
                         skill=SKILLS["ticket-triage"])
        triage: Triage = result.data
        run.step("intake_triage", "classify",
                 f"{triage.category}, {triage.priority} priority, next action '{triage.action}', confidence {triage.confidence:.2f}.",
                 input={"title": ticket.title, "description": ticket.description}, output=triage.model_dump(), llm=result)
    except (gateway.LLMUnavailable, gateway.OutputInvalid) as exc:
        degraded = True
        triage = Triage.model_validate(offline() | {"action": "human"})
        run.step("resilience_state", "degrade",
                 "Model unavailable or returned invalid output: classified with deterministic rules and routing to a person.",
                 status="failed", error=str(exc)[:500], output=triage.model_dump())
    return Intake(triage, language, ambiguous, injected, degraded)
