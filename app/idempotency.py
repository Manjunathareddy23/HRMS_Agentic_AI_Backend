import hashlib
import json
from collections.abc import Callable

from fastapi.encoders import jsonable_encoder
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .errors import conflict
from .models import IdempotencyRecord, utcnow

STALE_SECONDS = 300


def run_once(db: Session, user_id: int, key: str | None, request: object, action: Callable[[], object]):
    """Execute `action` at most once per (user, Idempotency-Key); replays return the stored response."""
    if not key:
        return action()
    fingerprint = hashlib.sha256(json.dumps(jsonable_encoder(request), sort_keys=True).encode()).hexdigest()
    entry = IdempotencyRecord(user_id=user_id, key=key[:120], fingerprint=fingerprint)
    db.add(entry)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        entry = db.scalar(select(IdempotencyRecord).where(IdempotencyRecord.user_id == user_id, IdempotencyRecord.key == key[:120]))
        if not entry:
            return action()
        if entry.fingerprint != fingerprint:
            raise conflict("This idempotency key was already used for a different request.", "Submit again.") from None
        if entry.response is None:
            elapsed = (utcnow() - entry.created_at).total_seconds()
            if elapsed > STALE_SECONDS:
                db.execute(delete(IdempotencyRecord).where(IdempotencyRecord.id == entry.id))
                db.commit()
                return run_once(db, user_id, key, request, action)
            raise conflict("This request is already being processed.", "Wait a moment, then refresh.") from None
        return entry.response["body"]
    try:
        result = action()
    except Exception:
        db.rollback()
        db.execute(delete(IdempotencyRecord).where(IdempotencyRecord.id == entry.id))
        db.commit()
        raise
    entry.response = {"body": jsonable_encoder(result)}
    db.commit()
    return result


def cleanup_stale(db: Session) -> int:
    """Remove expired idempotency records. Called by the scheduler."""
    result = db.execute(delete(IdempotencyRecord).where(IdempotencyRecord.expires_at < utcnow()))
    return result.rowcount
