"""Runtime settings stored in the database: token-saving toggles and budgets."""

from sqlalchemy.orm import Session

from .models import Setting

TOGGLES = ("exact_cache", "prompt_cache", "model_routing", "compression")


def get_toggles(db: Session) -> dict[str, bool]:
    stored = db.get(Setting, "token_saving")
    return {name: True for name in TOGGLES} | (stored.value if stored else {})


def set_toggles(db: Session, changes: dict[str, bool]) -> dict[str, bool]:
    value = get_toggles(db) | {k: bool(v) for k, v in changes.items() if k in TOGGLES}
    stored = db.get(Setting, "token_saving")
    if stored:
        stored.value = value
    else:
        db.add(Setting(key="token_saving", value=value))
    return value
