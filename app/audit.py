import hashlib

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .models import AuditEntry, AuditHead, utcnow
from .privacy import mask_pii


def _digest(prev: str, at: str, actor: str, action: str, entity: str, entity_id: str, details: str, approved_by: str) -> str:
    payload = "\x1f".join([prev, at, actor, action, entity, entity_id, details, approved_by])
    return hashlib.sha256(payload.encode()).hexdigest()


def record(db: Session, actor: str, action: str, entity: str, entity_id, details: str = "", approved_by: str | None = None):
    """Append to the hash chain inside the caller's transaction."""
    # The UPDATE takes a row/database write lock held until commit, so concurrent writers cannot fork the chain.
    db.execute(update(AuditHead).where(AuditHead.id == 1).values(count=AuditHead.count + 1))
    head = db.execute(select(AuditHead).where(AuditHead.id == 1).execution_options(populate_existing=True)).scalar_one()
    at = utcnow()
    details = mask_pii(details)[:2000]
    entry = AuditEntry(
        at=at, actor=actor, action=action, entity=entity, entity_id=str(entity_id), details=details,
        approved_by=approved_by, prev_hash=head.hash,
        hash=_digest(head.hash, at.isoformat(), actor, action, entity, str(entity_id), details, approved_by or ""),
    )
    head.hash = entry.hash
    db.add(entry)
    db.flush()
    return entry


def verify_chain(db: Session) -> bool:
    prev = "0" * 64
    for e in db.scalars(select(AuditEntry).order_by(AuditEntry.id)).yield_per(500):
        expected = _digest(prev, e.at.isoformat(), e.actor, e.action, e.entity, e.entity_id, e.details, e.approved_by or "")
        if e.prev_hash != prev or e.hash != expected:
            return False
        prev = e.hash
    head = db.execute(select(AuditHead.hash).where(AuditHead.id == 1)).scalar_one()
    return head == prev
