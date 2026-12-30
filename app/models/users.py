"""People and their saved preferences."""

from sqlalchemy import JSON, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .base import fk, pk


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = pk()
    email: Mapped[str] = mapped_column(String(200), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(String(30))
    department: Mapped[str] = mapped_column(String(60))
    team: Mapped[str | None] = mapped_column(String(60))
    country: Mapped[str] = mapped_column(String(60))
    manager_id: Mapped[int | None] = fk("users.id", nullable=True)
    active: Mapped[bool] = mapped_column(default=True)
    leave_balance: Mapped[float] = mapped_column(default=24)
    password_hash: Mapped[str | None] = mapped_column(String(200), nullable=True)
    emp_id: Mapped[str | None] = mapped_column(String(40), unique=True, nullable=True)
    must_change_password: Mapped[bool] = mapped_column(default=False)
    email_verified: Mapped[bool] = mapped_column(default=False)


class SavedView(Base):
    __tablename__ = "saved_views"
    __table_args__ = (UniqueConstraint("user_id", "tab", "name"),)
    id: Mapped[int] = pk()
    user_id: Mapped[int] = fk("users.id")
    tab: Mapped[str] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(String(60))
    filters: Mapped[dict] = mapped_column(JSON, default=dict)
