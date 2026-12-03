"""The email outbox: messages are written with the change they report, and sent after commit.

``queue_message`` adds one ``outbox`` row per recipient in the caller's transaction, so a failed
commit sends nothing (TD-015) and no recipient sees the others' addresses (TD-016). The worker's
``send_outbox`` step sends due rows later, each in its own transaction:

1. **Claim.** One guarded ``UPDATE`` bumps ``attempts`` and pushes ``next_attempt_at`` out by a
   lease (``CLAIM_LEASE_S``), then commits. Another worker's tick skips the row while the lease
   runs, so a message in flight is not sent twice. A worker that dies mid-send leaves the row to
   be retried once the lease ends.
2. **Send** through the ``Notifier``.
3. **Record.** ``sent``; or back off ``60·2^(n-1)`` s (at most an hour) after the n-th failed
   attempt; or ``failed``. A permanent message-level failure (a 5xx refusal of one address, bad
   content) fails the row after ``settings.outbox_max_attempts``. Anything else (connection
   refused, timeout, a TLS or certificate failure, authentication, or a temporary 4xx reply such
   as greylisting or throttling)
   fails it only after the row is also ``GIVE_UP_AFTER_S`` old, so an SMTP outage of several hours
   loses nothing (Review Focus 5).

A server-level failure also ends the batch and pauses the outbox step of this process
(``OutboxPause``), so a dead or slow server costs one probe per pause, not one timeout per pending
row on every tick. ``requeue_failed`` puts failed rows back (for the admin page). Logs carry row
ids, attempt counts and exception types only: never addresses, subjects, bodies or server
replies; ``last_error`` keeps the exception type and SMTP codes, not server text.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
import time
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, cast

from sqlalchemy import CursorResult, Insert, Table, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import new_id, utcnow
from reno_agents.db.models import Outbox
from reno_agents.emailaddr import strict_address
from reno_agents.notify.base import Notifier

log = logging.getLogger(__name__)

BASE_BACKOFF_S = 60
MAX_BACKOFF_S = 60 * 60  # an hour: a recovered server is found again quickly
GIVE_UP_AFTER_S = 60 * 60 * 24  # a server-level failure never fails a row younger than this
MAX_PAUSE_S = 15 * 60
CLAIM_LEASE_S = 600  # well over the SMTP timeout: a live send always finishes inside it
MAX_SUBJECT_CHARS = 200
MAX_ERROR_CHARS = 500
STEP_BUDGET_S = 60.0  # no new send starts after this long into one outbox step
MAX_ADDRESS_CHARS = 254
NO_SUBJECT = "(no subject)"
# Characters that would let one address field name a second recipient or a display name.
_ADDRESS_FORBIDDEN = frozenset(',;<>()[]\\"')
# Failures about one message: the batch goes on with the next row.
_MESSAGE_ERRORS: tuple[type[Exception], ...] = (
    smtplib.SMTPRecipientsRefused,
    smtplib.SMTPDataError,
    ValueError,
    UnicodeError,
)

_outbox: Table = Outbox.__table__  # type: ignore[assignment]


def one_line(text: str) -> str:
    """``text`` as a single header-safe line: no CR/LF, control or invisible format characters.

    Control and line/paragraph separators become spaces; format characters (zero-width, bidi
    overrides) are dropped; runs of whitespace collapse. At most ``MAX_SUBJECT_CHARS`` long.
    """
    out = []
    for ch in text:
        category = unicodedata.category(ch)
        if category == "Cf":
            continue
        out.append(" " if category[0] in "CZ" else ch)
    return " ".join("".join(out).split())[:MAX_SUBJECT_CHARS].strip()


def check_address(raw: str) -> str:
    """One plain address (``name@domain``), stripped. Raises ``ValueError`` for anything else.

    Display names, lists, encoded words, group syntax and any whitespace or control character are
    refused (``emailaddr.strict_address``), so an address can never smuggle in a header or a
    second recipient, and the mail library reads back exactly the address that was validated.
    """
    if not isinstance(raw, str):
        raise TypeError("a recipient address must be a string")
    try:
        return strict_address(raw)
    except ValueError:
        raise ValueError("invalid recipient address") from None


def queue_message(
    s: Session,
    to: Sequence[str],
    subject: str,
    body: str,
    *,
    dedupe_key: str | None = None,
) -> list[Outbox]:
    """Write one pending ``outbox`` row per recipient, in ``s``'s transaction. Never commits.

    Returns the rows written. Recipients are compared case-insensitively; a repeated address in
    ``to`` gets one row. With ``dedupe_key``, each row's stored key is
    ``<dedupe_key>|to:<address>``, and a key already in the table is skipped (a no-op), so a
    retried caller never queues the same message to the same person twice. The partial unique
    index ``uq_outbox_dedupe_key`` backs the check against a concurrent writer.

    The subject is reduced to one line (``one_line``). An invalid address raises ``ValueError``
    before anything is written.
    """
    if isinstance(to, str):
        raise TypeError("to must be a sequence of addresses, not a single string")
    recipients: dict[str, str] = {}  # casefolded address -> the first spelling given
    for raw in to:
        addr = check_address(raw)
        recipients.setdefault(addr.casefold(), addr)
    subject = one_line(subject) or NO_SUBJECT
    written: list[Outbox] = []
    for norm, addr in recipients.items():
        if dedupe_key is None:
            row = Outbox(to=[addr], subject=subject, body=body)
            s.add(row)
            s.flush()
            written.append(row)
            continue
        key = f"{dedupe_key}|to:{norm}"
        row_id = _insert_once(s, to=[addr], subject=subject, body=body, key=key)
        if row_id is not None:
            written.append(cast(Outbox, s.get(Outbox, row_id)))
    return written


def _insert_once(s: Session, *, to: list[str], subject: str, body: str, key: str) -> str | None:
    """Insert one keyed row, or nothing if the key exists. Returns the new id, or ``None``.

    ``INSERT … ON CONFLICT DO NOTHING`` on the partial unique index, not a savepoint: on SQLite
    the driver emits no BEGIN before a SAVEPOINT, so releasing the outermost one would commit the
    caller's transaction early.
    """
    dialect = s.get_bind().dialect.name
    ins: Insert
    if dialect == "sqlite":
        ins = sqlite.insert(_outbox)
    elif dialect == "postgresql":
        ins = postgresql.insert(_outbox)
    else:  # pragma: no cover - only SQLite and PostgreSQL are supported
        raise NotImplementedError(f"the outbox needs SQLite or PostgreSQL, got {dialect}")
    row_id = new_id()
    stmt = ins.values(
        id=row_id, to=to, subject=subject, body=body, dedupe_key=key
    ).on_conflict_do_nothing(
        index_elements=["dedupe_key"], index_where=_outbox.c.dedupe_key.is_not(None)
    )
    result = s.execute(stmt)
    return row_id if cast(CursorResult[Any], result).rowcount == 1 else None


class _Outcome(Enum):
    SENT = "sent"
    SKIPPED = "skipped"  # another worker holds it, or it is no longer due
    FAILED = "failed"  # this message failed; go on with the next
    STOP = "stop"  # the server failed; end the batch


@dataclass
class OutboxPause:
    """Per-process circuit breaker: after a server-level failure the outbox step sits out.

    The pause is ``60·2^(k-1)`` s for the k-th failure in a row (at most 15 minutes), and clears on
    the first message that goes through.
    """

    until: datetime | None = None
    strikes: int = 0

    def active(self, now: datetime) -> bool:
        return self.until is not None and now < self.until

    def trip(self, now: datetime) -> None:
        self.strikes += 1
        self.until = now + min(backoff(self.strikes), timedelta(seconds=MAX_PAUSE_S))

    def reset(self) -> None:
        self.until, self.strikes = None, 0


def backoff(attempts: int) -> timedelta:
    """Delay after the ``attempts``-th failed attempt: ``60·2^(n-1)`` s, at most an hour."""
    exponent = min(max(attempts - 1, 0), 32)
    return timedelta(seconds=min(BASE_BACKOFF_S * 2**exponent, MAX_BACKOFF_S))


def send_outbox(
    factory: sessionmaker[Session],
    notifier: Notifier,
    *,
    now: datetime,
    settings: Settings,
    limit: int = 50,
    pause: OutboxPause | None = None,
) -> int:
    """Send up to ``limit`` due pending rows, oldest first. Returns how many were sent.

    Each row is claimed, sent and recorded in its own short transactions (see the module
    docstring). Only committed rows are seen, so a message is never sent before the change it
    reports has committed. With a ``pause``, a server-level failure trips it, and while it is
    active this returns 0 at once.
    """
    if pause is not None and pause.active(now):
        return 0
    with factory() as s:
        ids = list(
            s.scalars(
                select(Outbox.id)
                .where(Outbox.status == "pending", Outbox.next_attempt_at <= now)
                .order_by(Outbox.created_at, Outbox.id)
                .limit(limit)
            )
        )
    sent = 0
    started = time.monotonic()
    for outbox_id in ids:
        if time.monotonic() - started > STEP_BUDGET_S:
            break  # a slow server must not keep the worker from its jobs: the rest wait a tick
        outcome = _send_one(factory, notifier, outbox_id, now=now, settings=settings)
        if outcome is _Outcome.SENT:
            sent += 1
            if pause is not None:
                pause.reset()
        elif outcome is _Outcome.STOP:
            if pause is not None:
                pause.trip(now)
            break
    return sent


def _send_one(
    factory: sessionmaker[Session],
    notifier: Notifier,
    outbox_id: str,
    *,
    now: datetime,
    settings: Settings,
) -> _Outcome:
    with factory() as s:
        # The lease runs from the real clock: a long batch must not hand out expired leases.
        lease_until = max(now, utcnow()) + timedelta(seconds=CLAIM_LEASE_S)
        claimed = s.execute(
            update(_outbox)
            .where(
                _outbox.c.id == outbox_id,
                _outbox.c.status == "pending",
                _outbox.c.next_attempt_at <= now,
            )
            .values(attempts=_outbox.c.attempts + 1, next_attempt_at=lease_until)
            .returning(
                _outbox.c.attempts,
                _outbox.c.to,
                _outbox.c.subject,
                _outbox.c.body,
                _outbox.c.created_at,
            )
        ).first()
        s.commit()
        if claimed is None:
            return _Outcome.SKIPPED
        attempts, to, subject, body, created_at = claimed

        try:
            notifier.send(list(to), subject, body)
        except Exception as exc:
            message_level = _is_message_level(exc)
            permanent = message_level and not _is_temporary(exc)
            final = attempts >= settings.outbox_max_attempts and (
                permanent or now - created_at >= timedelta(seconds=GIVE_UP_AFTER_S)
            )
            values: dict[str, Any] = {"last_error": _describe(exc)}
            if final:
                values["status"] = "failed"
            else:
                values["next_attempt_at"] = now + backoff(attempts)
            _record(s, outbox_id, attempts, values)
            log.warning(
                "outbox id=%s attempt=%d/%d %s: %s",
                outbox_id,
                attempts,
                settings.outbox_max_attempts,
                "failed for good" if final else "failed",
                type(exc).__name__,
            )
            return _Outcome.FAILED if message_level else _Outcome.STOP

        _record(s, outbox_id, attempts, {"status": "sent", "sent_at": now, "last_error": None})
        log.info("outbox id=%s sent attempt=%d", outbox_id, attempts)
        return _Outcome.SENT


def _is_message_level(exc: Exception) -> bool:
    """The failure is about this one message. No TLS failure is, although a refused certificate
    (``ssl.SSLCertVerificationError``) is also a ``ValueError``."""
    return isinstance(exc, _MESSAGE_ERRORS) and not isinstance(exc, ssl.SSLError)


def _is_temporary(exc: Exception) -> bool:
    """The server said "try later": every SMTP reply code involved is 4xx."""
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        codes = [code for code, _ in exc.recipients.values()]
    elif isinstance(exc, smtplib.SMTPResponseException):
        codes = [exc.smtp_code]
    else:
        return False
    return bool(codes) and all(400 <= code < 500 for code in codes)


def _describe(exc: Exception) -> str:
    """What ``last_error`` keeps: the exception type and SMTP codes, never server text or
    addresses (the admin page shows this)."""
    name = type(exc).__name__
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        codes = sorted({code for code, _ in exc.recipients.values()})
        return f"{name}: {', '.join(map(str, codes))}"[:MAX_ERROR_CHARS]
    if isinstance(exc, smtplib.SMTPResponseException):
        return f"{name}: {exc.smtp_code}"
    return name


def requeue_failed(s: Session, ids: Sequence[str] | None = None) -> int:
    """Put ``failed`` rows (all, or those in ``ids``) back to ``pending`` for another full round
    of attempts. Returns how many. For the admin page; the caller commits.

    The same row is reset, not a new one queued: its dedupe key still names it. ``created_at`` is
    reset too, so the give-up clock (``GIVE_UP_AFTER_S``) starts again.
    """
    stmt = update(_outbox).where(_outbox.c.status == "failed")
    if ids is not None:
        stmt = stmt.where(_outbox.c.id.in_(list(ids)))
    result = s.execute(
        stmt.values(
            status="pending",
            attempts=0,
            next_attempt_at=utcnow(),
            created_at=utcnow(),
            last_error=None,
        )
    )
    return cast(CursorResult[Any], result).rowcount


def _record(s: Session, outbox_id: str, attempts: int, values: dict[str, Any]) -> None:
    """Write the outcome if this claim still holds the row (same attempt, still pending)."""
    result = s.execute(
        update(_outbox)
        .where(
            _outbox.c.id == outbox_id,
            _outbox.c.status == "pending",
            _outbox.c.attempts == attempts,
        )
        .values(**values)
    )
    s.commit()
    if cast(CursorResult[Any], result).rowcount != 1:
        log.warning("outbox id=%s changed while it was being sent", outbox_id)
