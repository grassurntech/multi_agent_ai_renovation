"""Engine, session and column-type plumbing shared by every table."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy import (
    Connection,
    DateTime,
    Engine,
    MetaData,
    Numeric,
    String,
    bindparam,
    create_engine,
    event,
)
from sqlalchemy.engine import Dialect, make_url
from sqlalchemy.orm import DeclarativeBase, ORMExecuteState, Session, sessionmaker
from sqlalchemy.sql.expression import BindParameter
from sqlalchemy.types import TypeDecorator, TypeEngine

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


_QUANT = Decimal("0.000001")
_MAX_ABS = Decimal(10) ** 12  # Numeric(18, 6) holds 12 integer digits


class DecimalType(TypeDecorator[Decimal]):
    """Exact decimals: a canonical string on SQLite, ``Numeric(18, 6)`` elsewhere.

    Every dialect accepts exactly the same values: ``Decimal`` only (never float), finite, at most
    6 decimal places and 12 integer digits; anything else raises ``ValueError``/``TypeError``.
    On SQLite the value is stored as fixed-point text with 6 places (``"1.500000"``), so equal
    decimals have one representation: unique constraints and ``==`` lookups behave.
    """

    impl = String(40)
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        if dialect.name == "sqlite":
            return dialect.type_descriptor(String(40))
        return dialect.type_descriptor(Numeric(18, 6, asdecimal=True))

    def process_bind_param(self, value: Decimal | None, dialect: Dialect) -> Any:
        if value is None:
            return None
        if not isinstance(value, Decimal):
            raise TypeError(
                f"DecimalType accepts Decimal only, got {type(value).__name__}: {value!r}"
            )
        if not value.is_finite():
            raise ValueError(f"DecimalType needs a finite Decimal, got {value!r}")
        try:
            q = value.quantize(_QUANT)
        except InvalidOperation as exc:
            raise ValueError(f"DecimalType value out of range: {value!r}") from exc
        if q != value:
            raise ValueError(f"DecimalType allows at most 6 decimal places, got {value!r}")
        if abs(q) >= _MAX_ABS:
            raise ValueError(f"DecimalType allows at most 12 integer digits, got {value!r}")
        if q == 0:
            q = _QUANT * 0  # canonical zero, no negative zero
        return format(q, "f") if dialect.name == "sqlite" else q

    def process_result_value(self, value: Any, dialect: Dialect) -> Decimal | None:
        if value is None:
            return None
        return value if isinstance(value, Decimal) else Decimal(str(value))


class UtcDateTime(TypeDecorator[datetime]):
    """Timezone-aware UTC timestamps. Rejects naive input; re-attaches UTC where SQLite drops it."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("UtcDateTime needs a timezone-aware datetime, got a naive one")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = {
        Decimal: DecimalType(),
        datetime: UtcDateTime(),
    }


def new_id() -> str:
    """A fresh UUID4 string."""
    return str(uuid.uuid4())


def utcnow() -> datetime:
    """Current time, timezone-aware UTC."""
    return datetime.now(UTC)


SQLITE_BEGIN = "sqlite_begin"  # execution option: how a SQLite transaction starts (see below)
SQLITE_BUSY_TIMEOUT_S = 30.0  # how long a SQLite connection waits for the write lock

# How a SQLite transaction starts (execution option ``sqlite_begin``):
#   "immediate" (default) ``BEGIN IMMEDIATE`` when the transaction opens: the write lock is taken
#       before the first read, so a request that reads, checks and then writes cannot be overtaken
#       by another writer between the check and the write. Short writers (web POSTs, the CLI's
#       one-shot commands) use this.
#   "lazy"  pysqlite's own behaviour: reads run outside a transaction and ``BEGIN`` is issued
#       just before the first INSERT/UPDATE/DELETE. For sessions that may stay open for a long
#       time (a worker job across a model call, a slow upload, a GET page) so they never hold the
#       write lock while they only read. ``acquire_write_lock`` (called for every
#       ``SELECT ... FOR UPDATE``) takes the lock when such a session reaches a guard.
LAZY = "lazy"
IMMEDIATE = "immediate"


def make_engine(url: str, **kwargs: Any) -> Engine:
    """Create an engine. SQLite gets foreign keys on, WAL, a busy timeout and explicit transactions;
    file databases get their folder.

    Statement parameters are hidden from error messages (``hide_parameters``), so a failed
    write never puts a password hash or user text into a log or traceback.

    SQLite has one writer at a time and ignores ``SELECT ... FOR UPDATE``, so a "lock the row,
    re-read, check, write" guard only holds if the write lock is taken first. ``isolation_level``
    is switched off so this module (not pysqlite) decides when ``BEGIN`` runs; see ``IMMEDIATE``
    and ``LAZY`` above. PostgreSQL is untouched: its ``FOR UPDATE`` does the locking.
    """
    kwargs.setdefault("hide_parameters", True)
    parsed = make_url(url)
    is_sqlite = parsed.get_backend_name() == "sqlite"
    if is_sqlite:
        if parsed.database and parsed.database != ":memory:":
            Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
        connect_args = dict(kwargs.get("connect_args") or {})
        connect_args.setdefault("timeout", SQLITE_BUSY_TIMEOUT_S)
        kwargs["connect_args"] = connect_args
    engine = create_engine(url, **kwargs)
    if is_sqlite:

        @event.listens_for(engine, "connect")
        def _sqlite_connect(dbapi_connection: Any, _record: Any) -> None:
            dbapi_connection.isolation_level = None  # we decide when BEGIN runs
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

        @event.listens_for(engine, "begin")
        def _sqlite_begin(conn: Connection) -> None:
            raw = conn.connection.dbapi_connection
            if raw is None or raw.in_transaction:
                return  # a connection shared by sessions (tests): already inside a transaction
            if conn.get_execution_options().get(SQLITE_BEGIN, IMMEDIATE) == LAZY:
                raw.isolation_level = ""  # pysqlite begins (deferred) before the first write
            else:
                raw.isolation_level = None
                conn.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


def make_session_factory(engine: Engine, *, lazy: bool = False) -> sessionmaker[Session]:
    """Sessions for ``engine``. ``lazy=True`` makes every SQLite transaction start lazily (the
    worker and the CLI, whose sessions stay open across model calls); the default takes the write
    lock up front (see ``IMMEDIATE`` above). No effect on other databases."""
    bind = engine.execution_options(**{SQLITE_BEGIN: LAZY}) if lazy else engine
    return sessionmaker(bind, expire_on_commit=False)


def lazy_session(factory: sessionmaker[Session]) -> Session:
    """A session from ``factory`` whose SQLite transactions start lazily (a read-only GET)."""
    bind = factory.kw.get("bind")
    if isinstance(bind, Engine):
        return factory(bind=bind.execution_options(**{SQLITE_BEGIN: LAZY}))
    return factory()


def acquire_write_lock(session: Session) -> None:
    """SQLite only: make sure this session's transaction holds the write lock.

    A no-op for ``IMMEDIATE`` transactions (they hold it from the start), for a transaction that
    has already written, and on other databases. For a ``LAZY`` session that has only read so far
    it starts ``BEGIN IMMEDIATE`` now, so what the caller reads next is current and stays so
    until commit. Called automatically for every ``SELECT ... FOR UPDATE`` (ORM or Core
    select run through a ``Session``).

    Limit: inside an open SAVEPOINT of a lazy session that has not written yet, SQLite already
    counts a transaction as started, so this cannot upgrade it. Nothing runs a guard inside a
    SAVEPOINT today (they only wrap an ``add``); keep it that way.
    """
    conn = session.connection()
    if conn.dialect.name != "sqlite":
        return
    raw = conn.connection.dbapi_connection
    if raw is not None and not raw.in_transaction:
        raw.isolation_level = None
        conn.exec_driver_sql("BEGIN IMMEDIATE")


@event.listens_for(Session, "do_orm_execute")
def _for_update_takes_the_sqlite_write_lock(state: ORMExecuteState) -> None:
    # SQLite's compiler drops FOR UPDATE, so without this a guard such as ``apply_event``'s
    # "lock the unit, re-read it" would not lock anything in a lazy session.
    if state.is_select and getattr(state.statement, "_for_update_arg", None) is not None:
        acquire_write_lock(state.session)


def utc_param(name: str) -> BindParameter[datetime]:
    """Typed bind parameter for a timestamp.

    Rule: any ``text()`` SQL that compares against or writes a timestamp column must bind that
    value through this helper (``text(sql).bindparams(utc_param("now"))``). A plain datetime goes
    through sqlite3's default adapter and is stored/compared in a different string format.
    """
    return bindparam(name, type_=UtcDateTime())


@contextmanager
def sqlite_foreign_keys_off(connection: Connection) -> Iterator[None]:
    """Run a migration with SQLite foreign keys off (batch table recreates need it).

    ``PRAGMA foreign_keys`` is a no-op inside a transaction, so it is switched outside one.
    After a successful run ``PRAGMA foreign_key_check`` must be empty, else this raises. Other
    dialects pass straight through.
    """
    if connection.dialect.name != "sqlite":
        yield
        return
    if connection.in_transaction():
        connection.commit()
    connection.execution_options(**{SQLITE_BEGIN: LAZY})  # no BEGIN IMMEDIATE before the PRAGMA
    connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
    connection.commit()
    ok = False
    try:
        yield
        connection.commit()
        ok = True
    finally:
        violations = connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        connection.commit()
        if ok and violations:
            raise RuntimeError(f"foreign key violations after migration: {violations}")
