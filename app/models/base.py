"""Column helpers shared by every table."""

import uuid
from datetime import UTC, datetime

from sqlalchemy import ForeignKey
from sqlalchemy.orm import Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def new_id() -> str:
    return str(uuid.uuid4())


def pk() -> Mapped[int]:
    return mapped_column(primary_key=True)


def fk(target: str, **kwargs) -> Mapped[int]:
    return mapped_column(ForeignKey(target), **kwargs)
