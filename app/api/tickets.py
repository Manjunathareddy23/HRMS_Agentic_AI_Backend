import hashlib
import uuid
from datetime import timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, File, Header, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import chat, serialize, tickets, workers
from ..audit import record
from ..config import get_settings
from ..db import get_db
from ..errors import AppError, conflict, invalid, not_found
from ..idempotency import run_once
from ..models import Approval, Attachment, Conversation, Notification, Project, Ticket, User, utcnow
from ..notifications import notify, notify_parties
from ..orchestrators.approvals import decide_approval
from ..orchestrators.case_flow import run_case
from ..privacy import detect_language, looks_like_injection
from ..security import can, current_user, rate_limit, require, visible_tickets

router = APIRouter()


class NewTicket(BaseModel):
    title: str = Field(min_length=5, max_length=200)
    description: str = Field(min_length=10, max_length=8000)
    channel: str = Field(default="web", pattern="^(web|chat)$")
    category: str | None = None
    priority: str | None = None
    subject_employee_id: int | None = None
    project_id: int | None = None


class Comment(BaseModel):
    body: str = Field(min_length=1, max_length=4000)
    internal: bool = False


class Assignment(BaseModel):
    assignee_id: int


class StatusChange(BaseModel):
    status: str


class Reason(BaseModel):
    reason: str = Field(min_length=3, max_length=1000)


class Patch(BaseModel):
    priority: str | None = None
    category: str | None = None
    project_id: int | None = None


class Automation(Reason):
    action: str = Field(pattern="^(halt|takeover|resume)$")


class RunAgents(BaseModel):
    dry_run: bool = False


class BulkAssign(BaseModel):
    ticket_ids: list[int] = Field(min_length=1, max_length=100)
    assignee_id: int


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    conversation_id: str | None = None


def _mutate(db: Session, user: User, ticket_id: int, action: str, key: str | None, body: object, change):
    """Load with access control, authorise the action, apply it once, and return the fresh detail."""
    ticket = tickets.get_visible(db, user, ticket_id)

    def apply():
        tickets.require_action(db, user, ticket, action)
        change(ticket)
        db.commit()
        db.refresh(ticket)
        return serialize.ticket_detail(db, ticket, user)

    return run_once(db, user.id, key, [ticket_id, action, body], apply)


@router.post("/tickets", status_code=201)
def create_ticket(body: NewTicket, user: User = Depends(require("tickets:create")), db: Session = Depends(get_db),
                  idempotency_key: str | None = Header(default=None)):
    def apply():
        rate_limit(user)
        if body.project_id and not (can(user, "projects:read") and db.get(Project, body.project_id)):
            raise invalid("That project is not available to you.")
        ticket, duplicate = tickets.create_ticket(
            db, user, body.title, body.description, body.channel, body.category, body.priority,
            body.subject_employee_id, body.project_id, detect_language(body.description)[0])
        db.commit()
        workers.dispatch(db, ticket, user)
        db.refresh(ticket)
        return {"ticket": serialize.ticket_detail(db, ticket, user), "duplicate_of": duplicate.number if duplicate else None}

    return run_once(db, user.id, idempotency_key, body, apply)


@router.get("/tickets/{ticket_id}")
def get_ticket(ticket_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return serialize.ticket_detail(db, tickets.get_visible(db, user, ticket_id), user)


@router.post("/tickets/bulk-assign")
def bulk_assign(body: BulkAssign, user: User = Depends(require("tickets:manage")), db: Session = Depends(get_db),
                idempotency_key: str | None = Header(default=None)):
    def apply():
        assignee = db.get(User, body.assignee_id)
        if not assignee:
            raise not_found("User")
        updated, skipped = 0, []
        for ticket in db.scalars(select(Ticket).where(Ticket.id.in_(body.ticket_ids), visible_tickets(user))):
            if tickets.is_staff_for(user, ticket) and tickets.eligible_assignee(ticket, assignee) and ticket.status not in tickets.DONE:
                tickets.assign(db, ticket, assignee, actor=user)
                updated += 1
            else:
                skipped.append(f"{ticket.number} skipped (closed, not yours to manage, or conflict of interest)")
        db.commit()
        return {"updated": updated, "skipped": skipped}

    return run_once(db, user.id, idempotency_key, body, apply)


@router.post("/tickets/{ticket_id}/comments")
def comment(ticket_id: int, body: Comment, user: User = Depends(current_user), db: Session = Depends(get_db),
            idempotency_key: str | None = Header(default=None)):
    def change(ticket):
        if body.internal:
            tickets.require_action(db, user, ticket, "internal_comment")
        tickets.add_event(db, ticket, "commented", body.body, actor=user, internal=body.internal)
        record(db, user.email, "comment", "ticket", ticket.id, "internal note" if body.internal else "public comment")
        if not body.internal:
            notify_parties(db, ticket, "comment", f"new comment from {user.name}", skip=user.id)
        if ticket.status == "waiting_on_employee" and user.id == ticket.requester_id:
            tickets.set_status(db, ticket, "in_progress", actor=user, reason="Employee replied.")

    return _mutate(db, user, ticket_id, "comment", idempotency_key, body, change)


@router.post("/tickets/{ticket_id}/assign")
def assign(ticket_id: int, body: Assignment, user: User = Depends(current_user), db: Session = Depends(get_db),
           idempotency_key: str | None = Header(default=None)):
    def change(ticket):
        assignee = db.get(User, body.assignee_id)
        if not assignee:
            raise not_found("User")
        tickets.assign(db, ticket, assignee, actor=user)

    return _mutate(db, user, ticket_id, "assign", idempotency_key, body, change)


@router.post("/tickets/{ticket_id}/status")
def change_status(ticket_id: int, body: StatusChange, user: User = Depends(current_user), db: Session = Depends(get_db),
                  idempotency_key: str | None = Header(default=None)):
    return _mutate(db, user, ticket_id, f"transition:{body.status}", idempotency_key, body,
                   lambda ticket: tickets.set_status(db, ticket, body.status, actor=user))


@router.post("/tickets/{ticket_id}/escalate")
def escalate(ticket_id: int, body: Reason, user: User = Depends(current_user), db: Session = Depends(get_db),
             idempotency_key: str | None = Header(default=None)):
    return _mutate(db, user, ticket_id, "escalate", idempotency_key, body,
                   lambda ticket: tickets.escalate(db, ticket, body.reason, actor=user))


@router.post("/tickets/{ticket_id}/reopen")
def reopen(ticket_id: int, body: Reason, user: User = Depends(current_user), db: Session = Depends(get_db),
           idempotency_key: str | None = Header(default=None)):
    def change(ticket):
        tickets.set_status(db, ticket, "reopened", actor=user, reason=body.reason)
        ticket.due_at = utcnow() + timedelta(hours=tickets.SLA_HOURS[ticket.priority])
        ticket.sla_warned = ticket.sla_breached = False

    return _mutate(db, user, ticket_id, "reopen", idempotency_key, body, change)


@router.post("/tickets/{ticket_id}/contest")
def contest(ticket_id: int, body: Reason, user: User = Depends(current_user), db: Session = Depends(get_db),
            idempotency_key: str | None = Header(default=None)):
    def change(ticket):
        deciders = set(db.scalars(select(Approval.decided_by_id).where(Approval.ticket_id == ticket.id))) | {ticket.assignee_id}
        ticket.contested = True
        tickets.set_status(db, ticket, "reopened", actor=user, reason=f"Contested: {body.reason}")
        tickets.escalate(db, ticket, f"Employee contests the decision: {body.reason}", actor=user)
        ticket.due_at = utcnow() + timedelta(hours=tickets.SLA_HOURS[ticket.priority])
        # A different person reviews: not whoever decided or handled it before.
        reviewer = tickets.pick_assignee(db, ticket, exclude=deciders)
        if reviewer:
            tickets.assign(db, ticket, reviewer, actor=None, agent="Audit & Override Agent")

    return _mutate(db, user, ticket_id, "contest", idempotency_key, body, change)


@router.patch("/tickets/{ticket_id}")
def update_ticket(ticket_id: int, body: Patch, user: User = Depends(current_user), db: Session = Depends(get_db)):
    def change(ticket):
        if body.category and body.category not in tickets.CATEGORIES:
            raise invalid("Unknown category.")
        if body.priority and body.priority not in tickets.PRIORITIES:
            raise invalid("Unknown priority.")
        locked = {f for f in ticket.locked_fields.split(",") if f}
        locked |= {name for name, value in (("category", body.category), ("priority", body.priority)) if value}
        ticket.locked_fields = ",".join(sorted(locked))
        tickets.apply_classification(db, ticket, body.category, body.priority, actor=user)
        if body.project_id is not None:
            if body.project_id and not db.get(Project, body.project_id):
                raise not_found("Project")
            ticket.project_id = body.project_id or None
            tickets.add_event(db, ticket, "linked", "Project link updated", actor=user)

    return _mutate(db, user, ticket_id, "update", None, body, change)


@router.post("/tickets/{ticket_id}/automation")
def automation(ticket_id: int, body: Automation, user: User = Depends(current_user), db: Session = Depends(get_db),
               idempotency_key: str | None = Header(default=None)):
    def change(ticket):
        ticket.automation_halted = body.action != "resume"
        tickets.add_event(db, ticket, f"automation {body.action}", body.reason, actor=user)
        record(db, user.email, f"automation_{body.action}", "ticket", ticket.id, body.reason)
        if body.action == "takeover":
            tickets.assign(db, ticket, user, actor=user)
            if ticket.status not in ("in_progress", "pending_approval"):
                tickets.set_status(db, ticket, "in_progress", actor=user, reason="Taken over manually.")
            run = tickets.latest_run(db, ticket, "paused") or tickets.latest_run(db, ticket, "halted")
            if run:
                run.status, run.working_mode, run.terminal_reason, run.ended_at = "taken_over", "manual", "handover", utcnow()
        notify(db, [ticket.requester_id], ticket, "status_change", f"{ticket.number}: automation {body.action} by {user.name}")

    return _mutate(db, user, ticket_id, body.action, idempotency_key, body, change)


@router.post("/tickets/{ticket_id}/run-agents")
def run_agents(ticket_id: int, body: RunAgents, user: User = Depends(current_user), db: Session = Depends(get_db),
               idempotency_key: str | None = Header(default=None)):
    def change(ticket):
        if not body.dry_run:
            if tickets.pending_approval(db, ticket):
                raise conflict("This case is waiting for an approval.", "Decide the approval to continue.")
            if ticket.status in tickets.DONE:
                raise conflict("This case is already finished.", "Reopen it first.")
        rate_limit(user)
        run_case(db, ticket, user, mode="dry_run" if body.dry_run else "live")

    return _mutate(db, user, ticket_id, "dry_run" if body.dry_run else "run_agents", idempotency_key, body, change)


ALLOWED_TYPES = {
    ".pdf": ("application/pdf", b"%PDF"), ".png": ("image/png", b"\x89PNG"), ".jpg": ("image/jpeg", b"\xff\xd8\xff"),
    ".jpeg": ("image/jpeg", b"\xff\xd8\xff"),
    ".docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", b"PK"),
    ".xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", b"PK"),
    ".txt": ("text/plain", b""), ".csv": ("text/csv", b""),
}


@router.post("/tickets/{ticket_id}/attachments", status_code=201)
def upload(ticket_id: int, file: UploadFile = File(...), user: User = Depends(current_user), db: Session = Depends(get_db),
           idempotency_key: str | None = Header(default=None)):
    ticket = tickets.get_visible(db, user, ticket_id)
    settings = get_settings()
    name = Path(file.filename or "file").name[:200]
    suffix = Path(name).suffix.lower()
    data = file.file.read(settings.max_upload_bytes + 1)

    def apply():
        tickets.require_action(db, user, ticket, "attach")
        if suffix not in ALLOWED_TYPES:
            raise invalid(f"{suffix or 'This'} files are not accepted.", "Upload a PDF, image, Office, text or CSV file.")
        if not data or len(data) > settings.max_upload_bytes:
            raise invalid("The file is empty or larger than 5 MB.", "Attach a smaller, non-empty file.")
        content_type, magic = ALLOWED_TYPES[suffix]
        text_like = content_type.startswith("text/")
        if not data.startswith(magic) or (text_like and b"\x00" in data):
            raise invalid("The file content does not match its extension.", "Export the document again and retry.")
        settings.upload_dir.mkdir(parents=True, exist_ok=True)
        stored = f"{uuid.uuid4().hex}{suffix}"
        (settings.upload_dir / stored).write_bytes(data)
        attachment = Attachment(
            ticket_id=ticket.id, filename=name, stored_name=stored, content_type=content_type, size=len(data),
            sha256=hashlib.sha256(data).hexdigest(), uploaded_by_id=user.id,
            flagged=text_like and looks_like_injection(data.decode(errors="ignore")),
        )
        db.add(attachment)
        tickets.add_event(db, ticket, "attached", name, actor=user)
        record(db, user.email, "attach", "ticket", ticket.id, f"{name} sha256={attachment.sha256[:16]}")
        notify_parties(db, ticket, "comment", "a document was added", skip=user.id)
        db.commit()
        return serialize.attachment(db, attachment)

    return run_once(db, user.id, idempotency_key, [ticket_id, name, hashlib.sha256(data).hexdigest()], apply)


@router.get("/attachments/{attachment_id}/download")
def download(attachment_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    attachment = db.get(Attachment, attachment_id)
    if not attachment:
        raise not_found("Attachment")
    tickets.get_visible(db, user, attachment.ticket_id)
    path = get_settings().upload_dir / attachment.stored_name
    if not path.is_file():
        raise AppError(410, "This file is no longer available.", "Ask for it to be uploaded again.")
    return FileResponse(path, media_type=attachment.content_type, filename=attachment.filename,
                        headers={"X-Content-Type-Options": "nosniff"})


@router.get("/chat")
def conversations(user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(Conversation).where(Conversation.user_id == user.id).order_by(Conversation.updated_at.desc()).limit(30))
    return [{"id": c.id, "title": c.title, "updated_at": serialize.iso(c.updated_at)} for c in rows]


@router.get("/chat/{conversation_id}")
def conversation(conversation_id: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    from ..models import Message

    chat.get_conversation(db, user, conversation_id)
    rows = db.scalars(select(Message).where(Message.conversation_id == conversation_id).order_by(Message.id))
    return [chat.message_dict(db, m) for m in rows]


@router.post("/chat")
def send_chat(body: ChatIn, user: User = Depends(require("tickets:create")), db: Session = Depends(get_db),
              idempotency_key: str | None = Header(default=None)):
    def apply():
        rate_limit(user)
        return chat.handle(db, user, body.message, body.conversation_id)

    return run_once(db, user.id, idempotency_key, body, apply)


class Decision(BaseModel):
    decision: str = Field(pattern="^(approve|reject|send_back)$")
    comment: str = Field(default="", max_length=1000)


@router.get("/approvals")
def approvals(status: str = "pending", limit: int = 200, offset: int = 0, user: User = Depends(current_user),
              db: Session = Depends(get_db)):
    limit = min(limit, 200)
    visible = select(Ticket.id).where(visible_tickets(user))
    rows = db.scalars(select(Approval).where(Approval.status == status, Approval.ticket_id.in_(visible))
                      .order_by(Approval.created_at.desc()).offset(offset).limit(limit))
    return [serialize.approval(db, a, user) for a in rows]


@router.post("/approvals/{approval_id}/decide")
def decide(approval_id: int, body: Decision, user: User = Depends(require("approvals:decide")), db: Session = Depends(get_db),
           idempotency_key: str | None = Header(default=None)):
    item = db.get(Approval, approval_id)
    if not item:
        raise not_found("Approval")
    tickets.get_visible(db, user, item.ticket_id)

    def apply():
        decide_approval(db, user, item, body.decision, body.comment)
        return serialize.approval(db, item, user)

    return run_once(db, user.id, idempotency_key, [approval_id, body], apply)


@router.get("/notifications")
def notifications(limit: int = 50, offset: int = 0, user: User = Depends(current_user), db: Session = Depends(get_db)):
    from ..notifications import unread_count

    limit = min(limit, 200)
    rows = db.scalars(select(Notification).where(Notification.user_id == user.id)
                      .order_by(Notification.id.desc()).offset(offset).limit(limit)).all()
    return {
        "items": [{"id": n.id, "ticket_id": n.ticket_id, "type": n.type, "message": n.message, "read": n.read,
                   "created_at": serialize.iso(n.created_at)} for n in rows],
        "unread": unread_count(db, user.id),
    }


@router.post("/notifications/read-all", status_code=204)
def read_all(user: User = Depends(current_user), db: Session = Depends(get_db)):
    for n in db.scalars(select(Notification).where(Notification.user_id == user.id, Notification.read.is_(False))):
        n.read = True
    db.commit()


@router.post("/notifications/{notification_id}/read", status_code=204)
def read_one(notification_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    item = db.get(Notification, notification_id)
    if not item or item.user_id != user.id:
        raise not_found("Notification")
    item.read = True
    db.commit()
