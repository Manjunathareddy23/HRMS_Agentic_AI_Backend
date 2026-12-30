"""Authentication (OIDC/JWT), role permissions and record-level visibility."""

import threading
import time
from collections import defaultdict, deque
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta

import bcrypt
import jwt
from fastapi import Depends, Request
from sqlalchemy import and_, false, not_, or_, select, true
from sqlalchemy.orm import Session

from .config import get_settings
from .db import get_db
from .errors import AppError, forbidden
from .models import Approval, Ticket, User


def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode(), bcrypt.gensalt()).decode()


def verify_password(plain: str, hashed: str) -> bool:
    return bcrypt.checkpw(plain.encode(), hashed.encode())

_scoped_permissions: ContextVar[dict[int, set[str]]] = ContextVar("scoped_permissions", default={})

ROLE_PERMISSIONS: dict[str, set[str]] = {
    "employee": {"tickets:create", "tickets:read:own"},
    "manager": {"tickets:create", "tickets:read:own", "tickets:read:team", "tickets:read:dept", "tickets:manage", "approvals:decide", "projects:read"},
    "hr_officer": {
        "tickets:create", "tickets:read:own", "tickets:read:dept", "tickets:manage", "approvals:decide",
        "projects:read", "projects:write", "agents:read", "observability:read", "knowledge:write",
        "audit:read", "automation:halt",
    },
    "payroll_officer": {
        "tickets:create", "tickets:read:own", "tickets:read:dept", "tickets:manage", "approvals:decide",
        "projects:read", "projects:write", "agents:read", "observability:read", "automation:halt",
    },
}
ROLE_PERMISSIONS["admin"] = set().union(*ROLE_PERMISSIONS.values()) | {
    "tickets:read:all", "agents:admin", "cost:admin", "quality:run",
}

DEPARTMENT_SCOPE = {
    "hr_officer": ["HR Operations", "IT", "Legal"],
    "payroll_officer": ["Payroll", "Finance"],
}


def permissions_for(user: User) -> set[str]:
    granted = ROLE_PERMISSIONS.get(user.role, set())
    narrowed = _scoped_permissions.get({}).get(user.id)
    return granted & narrowed if narrowed else granted


def can(user: User, permission: str) -> bool:
    return permission in permissions_for(user)


def issue_token(user: User, hours: float = 8, scopes: set[str] | None = None) -> str:
    now = datetime.now(UTC)
    claims = {
        "sub": user.email, "role": user.role, "scope": " ".join(sorted(scopes or permissions_for(user))),
        "iss": "hiredesk-dev", "aud": "hiredesk-api", "iat": now, "exp": now + timedelta(hours=hours),
    }
    return jwt.encode(claims, get_settings().jwt_secret, algorithm="HS256")


_jwks_client: jwt.PyJWKClient | None = None
_jwks_created_at: float = 0
_JWKS_TTL = 3600


def decode_token(token: str) -> dict:
    global _jwks_client, _jwks_created_at
    settings = get_settings()
    if settings.auth_mode == "oidc":
        now = time.monotonic()
        if _jwks_client is None or now - _jwks_created_at > _JWKS_TTL:
            _jwks_client = jwt.PyJWKClient(settings.oidc_jwks_url, cache_keys=True, lifespan=_JWKS_TTL)
            _jwks_created_at = now
        key = _jwks_client.get_signing_key_from_jwt(token).key
        return jwt.decode(token, key, algorithms=["RS256", "ES256"], audience=settings.oidc_audience, issuer=settings.oidc_issuer)
    return jwt.decode(token, settings.jwt_secret, algorithms=["HS256"], audience="hiredesk-api", issuer="hiredesk-dev")


def user_from_token(db: Session, token: str) -> User:
    try:
        claims = decode_token(token)
    except jwt.PyJWTError as exc:
        raise AppError(401, "Your session is invalid or has expired.", "Sign in again.") from exc
    email = claims.get("email") or claims.get("sub", "")
    user = db.scalar(select(User).where(User.email == email.lower(), User.active))
    if not user:
        raise AppError(401, "No active HireDesk account matches this identity.", "Contact HR to be onboarded.")
    scopes = set(str(claims.get("scope", "")).split()) & ROLE_PERMISSIONS.get(user.role, set())
    if scopes:
        store = _scoped_permissions.get({}).copy()
        store[user.id] = scopes
        _scoped_permissions.set(store)
    return user


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        raise AppError(401, "Sign in to continue.", "Use the sign-in page.")
    return user_from_token(db, header[7:])


def require(permission: str):
    def dependency(user: User = Depends(current_user)) -> User:
        if not can(user, permission):
            raise forbidden()
        return user

    return dependency


def visible_tickets(user: User):
    """SQL predicate for every ticket the user may see. Used by all lists, views, search and exports."""
    clauses = [Ticket.requester_id == user.id]
    if can(user, "tickets:read:all"):
        clauses.append(true())
    if can(user, "tickets:read:team"):
        clauses.append(Ticket.requester_id.in_(select(User.id).where(User.manager_id == user.id)))
    if can(user, "tickets:read:dept"):
        dept_scope = DEPARTMENT_SCOPE.get(user.role)
        if dept_scope:
            clauses += [Ticket.departments_key.contains(f"|{d}|") for d in dept_scope]
        if user.role == "manager":
            clauses.append(Ticket.requester_id.in_(
                select(User.id).where(User.department == user.department, User.active)
            ))
        clauses.append(Ticket.assignee_id == user.id)
    if can(user, "approvals:decide"):
        clauses.append(
            Ticket.id.in_(select(Approval.ticket_id).where(or_(Approval.approver_id == user.id, Approval.decided_by_id == user.id)))
        )
    # Conflict of interest: a case about you (that you did not raise) is never visible to you.
    about_me = and_(Ticket.subject_employee_id == user.id, Ticket.requester_id != user.id)
    return and_(or_(false(), *clauses), or_(Ticket.subject_employee_id.is_(None), not_(about_me)))


def visible_user_ids(user: User):
    query = select(User.id).where(User.active)
    if can(user, "tickets:read:all") or can(user, "tickets:manage"):
        return query
    if can(user, "tickets:read:team"):
        return query.where(or_(User.id == user.id, User.manager_id == user.id))
    return query.where(User.id == user.id)


_hits: dict[int, deque] = defaultdict(deque)
_hits_lock = threading.Lock()
_redis_client = None
_redis_checked = False


def _get_redis():
    global _redis_client, _redis_checked
    if _redis_checked:
        return _redis_client
    _redis_checked = True
    url = get_settings().redis_url
    if url:
        try:
            import redis
            _redis_client = redis.Redis.from_url(url, decode_responses=True, socket_connect_timeout=2)
            _redis_client.ping()
        except Exception:
            _redis_client = None
    return _redis_client


def _rate_limit_redis(user: User, limit: int, r) -> None:
    key = f"hiredesk:ratelimit:{user.id}"
    try:
        pipe = r.pipeline(transaction=True)
        now = time.time()
        pipe.zremrangebyscore(key, 0, now - 60)
        pipe.zcard(key)
        pipe.zadd(key, {f"{now}": now})
        pipe.expire(key, 65)
        _, count, *_ = pipe.execute()
        if count >= limit:
            oldest = r.zrange(key, 0, 0, withscores=True)
            wait = int(60 - (now - oldest[0][1])) + 1 if oldest else 1
            raise AppError(429, "You're sending requests too quickly.", f"Try again in {wait} seconds.", {"Retry-After": str(wait)})
    except AppError:
        raise
    except Exception:
        _rate_limit_local(user, limit)


def _rate_limit_local(user: User, limit: int) -> None:
    now = time.monotonic()
    with _hits_lock:
        window = _hits[user.id]
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= limit:
            wait = int(60 - (now - window[0])) + 1
            raise AppError(429, "You're sending requests too quickly.", f"Try again in {wait} seconds.", {"Retry-After": str(wait)})
        window.append(now)


def rate_limit(user: User) -> None:
    limit = get_settings().requests_per_minute
    r = _get_redis()
    if r:
        _rate_limit_redis(user, limit, r)
    else:
        _rate_limit_local(user, limit)
