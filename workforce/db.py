import contextvars
import hashlib
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .settings import get_settings


class Base(DeclarativeBase):
    pass


def utcnow() -> datetime:
    """Naive UTC timestamp. All stored datetimes are UTC without tzinfo (portable across Postgres and SQLite)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


_engine = None
_Session: sessionmaker | None = None
TENANT_LOCKS = "tenant_locks"  # session.info key: company rows locked in the current transaction


@event.listens_for(Session, "before_flush")
def _tenant_lock_first(session, _ctx, _instances):
    """Writing a company's rows takes that company's lock first (see events.lock_tenant), in a fixed order."""
    if session.info.get("skip_tenant_lock") or session.get_bind().dialect.name != "postgresql":
        return
    tenants = {getattr(o, "tenant_id", None) for o in (*session.new, *session.dirty, *session.deleted)}
    from .events import lock_tenant
    for t in sorted(x for x in tenants if isinstance(x, str)):
        lock_tenant(session, t, required=False)


@event.listens_for(Session, "after_commit")
@event.listens_for(Session, "after_rollback")
def _release_tenant_locks(session):
    session.info.pop(TENANT_LOCKS, None)


def _make_engine(url: str):
    if url.startswith("sqlite"):
        # Increase timeout to 60s and enable busy handler for better multi-process handling
        eng = create_engine(url, connect_args={"check_same_thread": False, "timeout": 60})

        @event.listens_for(eng, "connect")
        def _pragmas(conn, _):
            conn.isolation_level = None  # let SQLAlchemy's begin hook control transactions
            cur = conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA busy_timeout=60000")  # 60 second busy timeout
            cur.close()

        @event.listens_for(eng, "begin")
        def _begin(conn):
            # SQLite has no row locks; take the write lock up front so concurrent writers queue instead of failing.
            conn.exec_driver_sql("BEGIN IMMEDIATE")

        return eng
    return create_engine(url, pool_pre_ping=True, pool_size=10, max_overflow=10)


# ---------------------------------------------------------------- row-level security
# With WORKFORCE_RLS on, every transaction declares whose rows it may see, and Postgres enforces it for the application
# role: a query that forgets its tenant filter finds nothing of anyone else's. Work that is not on behalf of one company
# (sign-in, the worker's queue across companies) runs in the "system" scope. This guards against mistakes in our own
# queries; the application runs no SQL written by users, so it is not offered as a defence against injection.
_scope: contextvars.ContextVar[str | None] = contextvars.ContextVar("workforce_tenant_scope", default=None)
SYSTEM_SCOPE = "system"


@contextmanager
def tenant_scope(slug: str):
    token = _scope.set(slug)
    try:
        yield
    finally:
        _scope.reset(token)


def set_scope(slug: str | None):
    return _scope.set(slug)


@event.listens_for(Session, "after_begin")
def _declare_scope(session, _transaction, connection):
    if connection.dialect.name == "postgresql" and get_settings().rls:
        connection.execute(text("SELECT set_config('app.scope', :s, true)"), {"s": _scope.get() or SYSTEM_SCOPE})


def apply_rls(conn) -> list[str]:
    """Turn row-level security on for every table holding company rows. It does not affect the table's owner or a
    superuser, so it is safe on a running system; it starts to bind once the application connects as its own role."""
    from sqlalchemy import inspect
    if conn.dialect.name != "postgresql":
        return []
    done = []
    insp = inspect(conn)
    for table in insp.get_table_names():
        if any(c["name"] == "tenant_id" for c in insp.get_columns(table)):
            conn.execute(text(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY'))
            conn.execute(text(f'DROP POLICY IF EXISTS tenant_scope ON "{table}"'))
            conn.execute(text(f"""CREATE POLICY tenant_scope ON "{table}"
                USING (current_setting('app.scope', true) = 'system' OR tenant_id = current_setting('app.scope', true))"""))
            done.append(table)
    return done


def configure(url: str | None = None) -> None:
    global _engine, _Session
    _engine = _make_engine(url or get_settings().database_url)
    _Session = sessionmaker(_engine, expire_on_commit=False)


def engine():
    if _engine is None:
        configure()
    return _engine


@contextmanager
def session() -> Session:
    if _Session is None:
        configure()
    # Retry on transient SQLite "database is locked" errors (common in demo with concurrent API + worker)
    for attempt in range(30):  # up to 30 seconds
        s = _Session()
        try:
            yield s
            s.commit()
            break
        except OperationalError as e:
            s.rollback()
            if "database is locked" in str(e).lower() and attempt < 29:
                s.close()
                time.sleep(1)
                continue
            raise
        except BaseException:
            s.rollback()
            raise
        finally:
            if s.is_active:
                s.close()


def is_postgres() -> bool:
    return engine().dialect.name == "postgresql"


@contextmanager
def exclusive(name: str):
    """Yields True if this process holds the named lock, False if another one does. With several workers on
    Postgres this keeps per-company housekeeping (syncs, rules, schedules) to one worker at a time. SQLite
    deployments run a single worker, so the lock is always granted."""
    if not is_postgres():
        yield True
        return
    key = int.from_bytes(hashlib.sha256(name.encode()).digest()[:8], "big", signed=True)
    with engine().connect() as conn:
        got = conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key}).scalar()
        conn.commit()
        try:
            yield bool(got)
        finally:
            if got:
                conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
                conn.commit()
