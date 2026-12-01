"""The email outbox: messages are written with the change they report, and sent after commit.

``queue_message`` adds one ``outbox`` row per recipient in the caller's transaction, so a failed
commit sends nothing (TD-015) and no recipient sees the others' addresses (TD-016). The worker's
``send_outbox`` step sends due rows later, each in its own transaction:

1. **Claim.** One guarded ``UPDATE`` bumps ``attempts`` and pushes ``next_attempt_at`` out by a
   lease (``CLAIM_LEASE_S``), then commits. Another worker's tick skips the row while the lease
   runs, so a message in flight is not sent twice. A worker that dies mid-send leaves the row to
   be retried once the lease ends.
2. **Send** through the ``Notifier``.
3. **Record.** ``sent``; or back off ``60·2^(n-1)`` s after the n-th failed attempt; or ``failed``
   after ``settings.outbox_max_attempts``.

A failure that points at the server rather than the message (connection refused, timeout,
authentication) ends the batch, so a dead or slow server costs one attempt per tick, not one
timeout per pending row. Logs carry row ids, attempt counts and exception types only: never
addresses, subjects, bodies or server replies.
"""

from __future__ import annotations

import logging
import smtplib
import unicodedata
from collections.abc import Sequence
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, cast

from sqlalchemy import CursorResult, Table, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import utcnow
from reno_agents.db.models import Outbox
from reno_agents.notify.base import Notifier

log = logging.getLogger(__name__)

BASE_BACKOFF_S = 60
MAX_BACKOFF_S = 60 * 60 * 24  # one day
CLAIM_LEASE_S = 600  # well over the SMTP timeout: a live send always finishes inside it
MAX_SUBJECT_CHARS = 200
MAX_ERROR_CHARS = 500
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
    """One bare address (``name@domain``), stripped. Raises ``ValueError`` for anything else.

    Display names, lists and any whitespace or control character are refused, so an address can
    never smuggle in a header or a second recipient.
    """
    if not isinstance(raw, str):
        raise TypeError("a recipient address must be a string")
    addr = raw.strip()
    local, at, domain = addr.rpartition("@")
    if (
        not at
        or not local
        or not domain
        or len(addr) > MAX_ADDRESS_CHARS
        or any(unicodedata.category(ch)[0] in "CZ" or ch in _ADDRESS_FORBIDDEN for ch in addr)
    ):
        raise ValueError("invalid recipient address")
    return addr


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
        key = None if dedupe_key is None else f"{dedupe_key}|to:{norm}"
        if key is not None and s.scalar(select(Outbox.id).where(Outbox.dedupe_key == key)):
            continue
        row = Outbox(to=[addr], subject=subject, body=body, dedupe_key=key)
        if key is None:
            s.add(row)
            s.flush()
        else:
            try:
                with s.begin_nested():
                    s.add(row)
            except IntegrityError:
                if s.scalar(select(Outbox.id).where(Outbox.dedupe_key == key)) is None:
                    raise
                continue
        written.append(row)
    return written


class _Outcome(Enum):
    SENT = "sent"
    SKIPPED = "skipped"  # another worker holds it, or it is no longer due
    FAILED = "failed"  # this message failed; go on with the next
    STOP = "stop"  # the server failed; end the batch


def backoff(attempts: int) -> timedelta:
    """Delay after the ``attempts``-th failed attempt: ``60·2^(n-1)`` s, at most a day."""
    exponent = min(max(attempts - 1, 0), 32)
    return timedelta(seconds=min(BASE_BACKOFF_S * 2**exponent, MAX_BACKOFF_S))


def send_outbox(
    factory: sessionmaker[Session],
    notifier: Notifier,
    *,
    now: datetime,
    settings: Settings,
    limit: int = 50,
) -> int:
    """Send up to ``limit`` due pending rows, oldest first. Returns how many were sent.

    Each row is claimed, sent and recorded in its own short transactions (see the module
    docstring). Only committed rows are seen, so a message is never sent before the change it
    reports has committed.
    """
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
    for outbox_id in ids:
        outcome = _send_one(factory, notifier, outbox_id, now=now, settings=settings)
        if outcome is _Outcome.SENT:
            sent += 1
        elif outcome is _Outcome.STOP:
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
            .returning(_outbox.c.attempts, _outbox.c.to, _outbox.c.subject, _outbox.c.body)
        ).first()
        s.commit()
        if claimed is None:
            return _Outcome.SKIPPED
        attempts, to, subject, body = claimed

        try:
            notifier.send(list(to), subject, body)
        except Exception as exc:
            final = attempts >= settings.outbox_max_attempts
            values: dict[str, Any] = {
                "last_error": f"{type(exc).__name__}: {exc}"[:MAX_ERROR_CHARS]
            }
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
            return _Outcome.FAILED if isinstance(exc, _MESSAGE_ERRORS) else _Outcome.STOP

        _record(s, outbox_id, attempts, {"status": "sent", "sent_at": now, "last_error": None})
        log.info("outbox id=%s sent attempt=%d", outbox_id, attempts)
        return _Outcome.SENT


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
