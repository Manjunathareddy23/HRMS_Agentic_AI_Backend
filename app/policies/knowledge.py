"""Approved company knowledge: versioned policies, section chunking and BM25 retrieval with citations."""

import math
import re
from collections import Counter
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..audit import record
from ..config import get_settings
from ..errors import conflict, invalid, not_found
from ..models import Policy, User, utcnow

_STOP = set("a an and are as at be but by can do does for from get have how i in is it me much my of on or our "
            "please should that the their there this to want was we what when where which who will with you your "
            "need many days day take takes taking off allowed give may "
            # Filler words in other supported languages, so they don't dilute the match score.
            "cuántos cuantos cuánto días dias de tengo tiene por año al mi el la los las que cómo como qué es para hola "
            "combien jours je par an les mes mon ai puis est wie viele tage ich im pro jahr habe mein der die das".split())
_SYNONYMS = {
    "vacation": "leave", "holiday": "leave", "pto": "leave", "vacaciones": "leave", "vacances": "leave",
    "urlaub": "leave", "congé": "leave", "salary": "pay", "payslip": "pay", "paycheck": "pay", "wfh": "remote",
    "expense": "reimbursement", "claim": "reimbursement", "tds": "tax", "moving": "relocation", "relocating": "relocation",
}
MIN_SCORE = 1.2


@dataclass(frozen=True)
class Chunk:
    policy_key: str
    title: str
    version: int
    section: str
    text: str


def tokens(text: str) -> list[str]:
    out = []
    for word in re.findall(r"[^\W_]+", text.lower()):
        word = _SYNONYMS.get(word, word)
        if len(word) > 4 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        if word not in _STOP and len(word) > 1:
            out.append(_SYNONYMS.get(word, word))
    return out


def sections(content: str) -> list[tuple[str, str]]:
    parts = re.split(r"(?m)^##\s+(.+)$", content)
    result = [("Overview", parts[0].strip())] if parts[0].strip() else []
    result += [(title.strip(), body.strip()) for title, body in zip(parts[1::2], parts[2::2]) if body.strip()]
    return result


def approved_chunks(db: Session) -> list[Chunk]:
    policies = db.scalars(select(Policy).where(Policy.status == "approved"))
    return [Chunk(p.key, p.title, p.version, name, body) for p in policies for name, body in sections(p.content)]


def search(db: Session, query: str, limit: int = 4) -> list[Chunk]:
    """Returns nothing when there is no confident match, so callers say so instead of guessing."""
    # "Days off" in a question means requesting leave; policy text is indexed as written.
    terms = set(tokens(re.sub(r"(?i)\b(days?|time) off\b", "request leave", query)))
    chunks = approved_chunks(db)
    if not terms or not chunks:
        return []
    docs = [Counter(tokens(f"{c.title} {c.section} {c.section} {c.text}")) for c in chunks]
    avg = sum(sum(d.values()) for d in docs) / len(docs)
    df = {t: sum(t in d for d in docs) for t in terms}
    # A real model judges relevance itself (and must cite), so paraphrases need only one meaningful match.
    # The offline stand-in cannot judge, so it needs half of the question covered.
    required = 1 if get_settings().portkey_api_key else max(1, math.ceil(len(terms) * 0.5))
    scored = []
    for chunk, doc in zip(chunks, docs):
        length = sum(doc.values())
        matched = [t for t in terms if t in doc]
        score = sum(
            math.log(1 + (len(docs) - df[t] + 0.5) / (df[t] + 0.5)) * doc[t] * 2.2 / (doc[t] + 1.2 * (0.25 + 0.75 * length / avg))
            for t in matched
        )
        if score >= MIN_SCORE and len(matched) >= required:
            scored.append((score, chunk))
    scored.sort(key=lambda s: -s[0])
    best = scored[0][0] if scored else 0
    return [c for s, c in scored[:limit] if s >= best * 0.5]


def create_version(db: Session, user: User, key: str, title: str, category: str, content: str) -> Policy:
    if not sections(content):
        raise invalid("The policy has no content.")
    latest = db.scalar(select(func.max(Policy.version)).where(Policy.key == key)) or 0
    policy = Policy(key=key, title=title, category=category, content=content, version=latest + 1, status="draft")
    db.add(policy)
    db.flush()
    record(db, user.email, "policy_draft", "policy", key, f"v{policy.version} drafted")
    return policy


def activate(db: Session, user: User, policy: Policy, action: str = "policy_approve") -> Policy:
    for other in db.scalars(select(Policy).where(Policy.key == policy.key, Policy.status == "approved")):
        other.status, other.updated_at = "retired", utcnow()
    policy.status, policy.approved_by_id, policy.updated_at = "approved", user.id, utcnow()
    record(db, user.email, action, "policy", policy.key, f"v{policy.version} active", approved_by=user.email)
    return policy


def rollback(db: Session, user: User, key: str, version: int) -> Policy:
    policy = db.scalar(select(Policy).where(Policy.key == key, Policy.version == version))
    if not policy:
        raise not_found("Policy version")
    if policy.status != "retired":
        raise conflict("Only a previously approved (retired) version can be restored.")
    return activate(db, user, policy, "policy_rollback")
