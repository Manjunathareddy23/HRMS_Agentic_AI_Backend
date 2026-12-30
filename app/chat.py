"""Chat channel: policy questions are answered with citations; anything actionable becomes a ticket."""

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import tickets
from .agents.registry import title_of
from .agents.runtime import LimitExceeded, Run
from .agents.schemas import classify
from .config import get_settings
from .errors import not_found
from .llm import gateway
from .models import Conversation, Message, User, utcnow
from .orchestrators.case_flow import run_case
from .orchestrators.routing import orchestrators_for
from .privacy import detect_language, looks_like_injection
from .serialize import iso
from .subagents.policy_compliance import answer_from_policy
from .tools import ToolError

_GREETING = re.compile(r"(?i)^\s*(hi|hello|hey|hola|bonjour|hallo|namaste|thanks|thank you)[\s!.]*$")
_TEMPLATES = {
    "greeting": {
        "en": "Hello! Ask me about a policy, or tell me what you need and I'll open a tracked request.",
        "es": "¡Hola! Pregúntame sobre una política o dime qué necesitas y abriré una solicitud.",
        "fr": "Bonjour ! Posez une question ou décrivez votre besoin et j'ouvrirai une demande.",
        "de": "Hallo! Fragen Sie nach einer Richtlinie oder beschreiben Sie Ihr Anliegen.",
    },
    "created": {
        "en": "I've opened {number} for you. Status: {status}.",
        "es": "He abierto {number}. Estado: {status}.",
        "fr": "J'ai ouvert {number}. Statut : {status}.",
        "de": "Ich habe {number} angelegt. Status: {status}.",
        "hi": "मैंने {number} बना दिया है। स्थिति: {status}।",
    },
}


def _template(kind: str, language: str, **values) -> str:
    return _TEMPLATES[kind].get(language, _TEMPLATES[kind]["en"]).format(**values)


def message_dict(db: Session, m: Message) -> dict:
    from .models import Ticket

    ticket = db.get(Ticket, m.ticket_id) if m.ticket_id else None
    return {"role": m.role, "content": m.content, "citations": m.citations,
            "ticket": {"id": ticket.id, "number": ticket.number} if ticket else None, "run_id": m.run_id,
            "handoff": m.handoff, "created_at": iso(m.created_at)}


def get_conversation(db: Session, user: User, conversation_id: str) -> Conversation:
    conversation = db.get(Conversation, conversation_id)
    if not conversation or conversation.user_id != user.id:
        raise not_found("Conversation")
    return conversation


def _is_question(text: str) -> bool:
    triage = classify(text[:120], text)
    return triage["action"] == "answer" or (triage["action"] == "human" and triage["category"] in ("policy", "other", "benefits") and "?" in text)


def handle(db: Session, user: User, text: str, conversation_id: str | None) -> dict:
    text = text.strip()
    language, _ambiguous = detect_language(text)
    if conversation_id:
        conversation = get_conversation(db, user, conversation_id)
    else:
        conversation = Conversation(user_id=user.id, title=text[:80], facts=[])
        db.add(conversation)
        db.flush()
    db.add(Message(conversation_id=conversation.id, role="user", content=text))
    reply = Message(conversation_id=conversation.id, role="assistant", content="", citations=[])
    injected = looks_like_injection(text)

    if _GREETING.match(text):
        reply.content = _template("greeting", language)
    elif not injected and _is_question(text):
        run = Run(db, None, user)
        run.row.ticket_type = "policy"
        try:
            history = db.scalars(select(Message).where(Message.conversation_id == conversation.id).order_by(Message.id)).all()
            question = text
            # Short follow-ups ("and for sick days?") need the previous turn for context.
            previous = [m.content for m in history[:-1] if m.role == "user"]
            if previous and len(text.split()) < 6:
                question = f"{previous[-1]} {text}"
            if run.toggles.get("compression"):
                compressed = gateway.compress_history(
                    [{"role": m.role, "content": m.content} for m in history], conversation.facts,
                    get_settings().context_token_budget)
                conversation.summary = compressed[0]["content"][:2000] if len(compressed) < len(history) else conversation.summary
            run.lead = orchestrators_for(classify(question, question)["departments"])[0]
            run.row.orchestrator = title_of(run.lead)
            answer, citations, verified = answer_from_policy(run, question, language)
            reply.content, reply.citations, reply.handoff = answer.answer, citations, not verified
            if not verified:
                reply.content += " Send “raise a ticket” with details and an officer will take it."
            elif classify(question, question)["category"] == "leave" and re.search(r"(?i)^\s*(can|could|may) i\b", text):
                reply.content += " To request it, send “I request 3 days of leave” with your number of days; your manager decides."
            run.finish("completed", "completion" if verified else "handover")
        except (gateway.LLMUnavailable, gateway.OutputInvalid, LimitExceeded, ToolError) as exc:
            run.step("resilience_state", "degrade", "Could not answer automatically.", status="failed", error=str(exc))
            run.finish("failed", "limit_exhausted" if isinstance(exc, LimitExceeded) else "failure")
            # The technical cause stays in the trace; employees get a plain message.
            problem = "The AI model is currently unavailable." if isinstance(exc, gateway.LLMUnavailable) else str(exc)
            reply.content = (f"{problem} Your message is saved. Next step: use New request to send it to a person, "
                             "or try again in a few minutes.")
            reply.handoff = True
        reply.run_id = run.row.id
    else:
        title = re.sub(r"\s+", " ", text)[:120]
        ticket, duplicate = tickets.create_ticket(db, user, title, text, "chat", language=language)
        db.commit()
        run = run_case(db, ticket, user)
        db.refresh(ticket)
        content = _template("created", language, number=ticket.number, status=tickets.label(ticket.status))
        if duplicate:
            content += f" It looks like a repeat of {duplicate.number}, so I linked them."
        latest = ticket.resolution or _latest_note(db, ticket.id)
        if latest:
            content += f"\n\n{latest}"
        reply.content, reply.ticket_id, reply.run_id = content, ticket.id, run.id
        reply.handoff = run.terminal_reason in ("handover", "failure", "limit_exhausted", "halted_by_human")
        conversation.facts = [*conversation.facts, f"{ticket.number}: {tickets.label(ticket.category)}, {tickets.label(ticket.status)}"][-10:]

    conversation.updated_at = utcnow()
    db.add(reply)
    db.commit()
    return {"conversation_id": conversation.id, "message": message_dict(db, reply), "language": language}


def _latest_note(db: Session, ticket_id: int) -> str:
    from .models import TicketEvent

    note = db.scalar(select(TicketEvent.detail).where(
        TicketEvent.ticket_id == ticket_id, TicketEvent.action == "handed over").order_by(TicketEvent.id.desc()).limit(1))
    return note or ""
