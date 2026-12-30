from collections.abc import Iterator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


def make_engine(url: str) -> Engine:
    if not url.startswith("sqlite"):
        return create_engine(url, pool_pre_ping=True, pool_size=10, max_overflow=20)
    engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

    @event.listens_for(engine, "connect")
    def _pragmas(conn, _record):
        cursor = conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


engine = make_engine(get_settings().database_url)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def get_db() -> Iterator[Session]:
    with SessionLocal() as db:
        try:
            yield db
        except Exception:
            db.rollback()
            raise


# The audit log is append-only at the database level, not just in application code.
_SQLITE_GUARDS = [
    f"CREATE TRIGGER IF NOT EXISTS audit_no_{op} BEFORE {op.upper()} ON audit_entries "
    "BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END"
    for op in ("update", "delete")
]
_PG_GUARDS = [
    "CREATE OR REPLACE FUNCTION audit_append_only() RETURNS trigger AS $$ "
    "BEGIN RAISE EXCEPTION 'audit log is append-only'; END $$ LANGUAGE plpgsql",
    "DROP TRIGGER IF EXISTS audit_guard ON audit_entries",
    "CREATE TRIGGER audit_guard BEFORE UPDATE OR DELETE ON audit_entries "
    "FOR EACH ROW EXECUTE FUNCTION audit_append_only()",
]


def check_schema(bind: Engine) -> None:
    """Refuse to share a database with someone else's (or an older app's) tables of the same name."""
    inspector = inspect(bind)
    existing = set(inspector.get_table_names())
    clashes = [
        table.name for table in Base.metadata.sorted_tables
        if table.name in existing and not set(table.columns.keys()) <= {c["name"] for c in inspector.get_columns(table.name)}
    ]
    if clashes:
        raise RuntimeError(
            f"The database '{bind.url.database}' already has different tables named {', '.join(sorted(clashes))}. "
            "HireDesk has not changed anything. Point DATABASE_URL at a new, empty database."
        )


def init_db(bind: Engine | None = None) -> None:
    from . import models

    bind = bind or engine
    check_schema(bind)
    Base.metadata.create_all(bind)
    guards = _SQLITE_GUARDS if bind.dialect.name == "sqlite" else _PG_GUARDS
    with bind.begin() as conn:
        for statement in guards:
            conn.execute(text(statement))
    with Session(bind) as db:
        if not db.get(models.AuditHead, 1):
            db.add(models.AuditHead(id=1, hash="0" * 64, count=0))
            db.commit()
