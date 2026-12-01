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
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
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


def make_engine(url: str, **kwargs: Any) -> Engine:
    """Create an engine. SQLite gets foreign keys on and WAL; file databases get their folder.

    Statement parameters are hidden from error messages (``hide_parameters``), so a failed
    write never puts a password hash or user text into a log or traceback.
    """
    kwargs.setdefault("hide_parameters", True)
    parsed = make_url(url)
    is_sqlite = parsed.get_backend_name() == "sqlite"
    if is_sqlite and parsed.database and parsed.database != ":memory:":
        Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(url, **kwargs)
    if is_sqlite:

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

    return engine


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)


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
