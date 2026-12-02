"""Email outbox: one row per recipient, dedupe, send after commit, backoff (Review Focus 5).

Rows are written in the caller's transaction and sent by the worker after commit, one message
per recipient, so a failed commit sends nothing and no one sees the other recipients (TD-015,
TD-016).
"""

import logging
import os
import smtplib
from collections.abc import Iterator, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory, utcnow
from reno_agents.db.models import Outbox
from reno_agents.notify.base import MemoryNotifier
from reno_agents.notify.outbox import (
    OutboxPause,
    one_line,
    queue_message,
    requeue_failed,
    send_outbox,
)
from reno_agents.notify.smtp import SmtpNotifier


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    eng = make_engine(f"sqlite:///{tmp_path / 'outbox.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng, lazy=True)  # as reno-worker does
    eng.dispose()


@pytest.fixture
def settings() -> Settings:
    return Settings(smtp_host="smtp.example.com", smtp_user="reno", smtp_password="pw-example")


def _rows(factory: sessionmaker[Session]) -> list[Outbox]:
    with factory() as s:
        return list(s.scalars(select(Outbox).order_by(Outbox.created_at, Outbox.id)))


def _queue(factory: sessionmaker[Session], to: Sequence[str], **kw: Any) -> None:
    with factory() as s:
        queue_message(s, to, kw.pop("subject", "[Reno] Hello"), kw.pop("body", "Body"), **kw)
        s.commit()


class FakeSmtp:
    """Stands in for ``smtplib.SMTP``. ``down`` makes connecting raise ``SMTPConnectError``."""

    down = False
    delivered: list[Any] = []

    def __init__(self, host: str, port: int, timeout: float) -> None:
        if FakeSmtp.down:
            raise smtplib.SMTPConnectError(421, b"service not available")

    def __enter__(self) -> "FakeSmtp":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def quit(self) -> None:
        return None

    def close(self) -> None:
        return None

    def starttls(self, context: Any = None) -> None:
        return None

    def login(self, user: str, password: str) -> None:
        return None

    def send_message(self, msg: Any, from_addr: Any = None, to_addrs: Any = None) -> None:
        FakeSmtp.delivered.append(msg)


@pytest.fixture
def fake_smtp() -> Iterator[type[FakeSmtp]]:
    FakeSmtp.down = False
    FakeSmtp.delivered = []
    yield FakeSmtp
    FakeSmtp.down = False
    FakeSmtp.delivered = []


# --- queue_message ------------------------------------------------------------------------------


def test_queue_writes_one_row_per_recipient(factory: sessionmaker[Session]) -> None:
    with factory() as s:
        rows = queue_message(
            s, ["a@example.com", "b@example.com"], "[Reno] Hi", "Body", dedupe_key="k"
        )
        s.commit()
        assert len(rows) == 2
    stored = _rows(factory)
    assert sorted(r.to for r in stored) == [["a@example.com"], ["b@example.com"]]
    assert {(r.status, r.attempts, r.subject, r.body) for r in stored} == {
        ("pending", 0, "[Reno] Hi", "Body")
    }
    assert all(r.dedupe_key and r.to[0].casefold() in r.dedupe_key for r in stored)


def test_repeated_dedupe_key_and_recipient_is_a_no_op(factory: sessionmaker[Session]) -> None:
    _queue(factory, ["a@example.com", "b@example.com"], dedupe_key="summary:2026-12-01")
    with factory() as s:
        again = queue_message(
            s,
            ["A@Example.com", "c@example.com", "c@example.com"],
            "[Reno] Hi",
            "Body",
            dedupe_key="summary:2026-12-01",
        )
        s.commit()
    assert [r.to for r in again] == [["c@example.com"]]
    assert sorted(r.to[0] for r in _rows(factory)) == [
        "a@example.com",
        "b@example.com",
        "c@example.com",
    ]


def test_queue_without_dedupe_key_always_writes(factory: sessionmaker[Session]) -> None:
    _queue(factory, ["a@example.com"])
    _queue(factory, ["a@example.com"])
    assert len(_rows(factory)) == 2


def test_subject_header_injection_neutralised(
    factory: sessionmaker[Session], settings: Settings, fake_smtp: type[FakeSmtp]
) -> None:
    hostile = "[Reno] U-1\r\nBcc: evil@example.com\n\x00Subject: x y‮"
    _queue(factory, ["a@example.com"], subject=hostile)

    [row] = _rows(factory)
    assert row.subject == "[Reno] U-1 Bcc: evil@example.com Subject: x y"
    assert one_line(hostile) == row.subject

    notifier = SmtpNotifier(settings, smtp_class=fake_smtp)
    assert send_outbox(factory, notifier, now=utcnow(), settings=settings) == 1
    [msg] = fake_smtp.delivered
    assert msg["Bcc"] is None
    assert msg["To"] == "a@example.com"
    assert "\n" not in msg["Subject"] and "\r" not in msg["Subject"]
    headers = msg.as_string().split("\n\n", 1)[0].splitlines()
    assert not any(h.startswith(("Bcc:", "Subject: x")) for h in headers)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "no-at-sign",
        "a@example.com\r\nBcc: evil@example.com",
        "a@example.com, b@example.com",
        "Name <a@example.com>",
        "a@exa mple.com",
    ],
)
def test_bad_recipient_is_refused(factory: sessionmaker[Session], bad: str) -> None:
    with factory() as s, pytest.raises(ValueError):
        queue_message(s, [bad], "[Reno] Hi", "Body")


def test_a_bare_string_recipient_is_refused(factory: sessionmaker[Session]) -> None:
    with factory() as s, pytest.raises(TypeError):
        queue_message(s, "a@example.com", "[Reno] Hi", "Body")


# --- send_outbox --------------------------------------------------------------------------------


def test_nothing_is_sent_before_commit(factory: sessionmaker[Session], settings: Settings) -> None:
    notifier = MemoryNotifier()
    with factory() as s:
        queue_message(s, ["a@example.com"], "[Reno] Hi", "Body")
        s.flush()
        assert send_outbox(factory, notifier, now=utcnow(), settings=settings) == 0
        s.rollback()  # the change it reported failed: the email is gone too
    assert send_outbox(factory, notifier, now=utcnow(), settings=settings) == 0
    assert notifier.sent == [] and _rows(factory) == []


def test_pending_rows_are_sent_once_each(
    factory: sessionmaker[Session], settings: Settings
) -> None:
    _queue(factory, ["a@example.com", "b@example.com"], body="Hello")
    notifier = MemoryNotifier()

    now = utcnow()
    assert send_outbox(factory, notifier, now=now, settings=settings) == 2
    assert send_outbox(factory, notifier, now=now + timedelta(days=1), settings=settings) == 0

    assert sorted(m.to for m in notifier.sent) == [("a@example.com",), ("b@example.com",)]
    assert all(r.status == "sent" and r.sent_at is not None for r in _rows(factory))


def test_smtp_down_retries_with_backoff_then_failed(
    factory: sessionmaker[Session], fake_smtp: type[FakeSmtp]
) -> None:
    """Server failures back off 60, 120, 240 ... s (at most an hour) and fail the row only once
    it is a day old, so an outage of hours loses nothing."""
    settings = Settings(smtp_host="smtp.example.com")
    _queue(factory, ["a@example.com"])
    fake_smtp.down = True
    notifier = SmtpNotifier(settings, smtp_class=fake_smtp)

    now = utcnow()
    delays: list[float] = []
    for attempt in range(1, 200):
        assert send_outbox(factory, notifier, now=now, settings=settings) == 0
        [row] = _rows(factory)
        assert row.attempts == attempt
        assert row.last_error == "SMTPConnectError: 421"
        if row.status == "failed":
            break
        delays.append((row.next_attempt_at - now).total_seconds())
        # Not due yet: a tick before the backoff ends doesn't try again.
        early = now + timedelta(seconds=delays[-1] - 1)
        assert send_outbox(factory, notifier, now=early, settings=settings) == 0
        assert _rows(factory)[0].attempts == attempt
        now = row.next_attempt_at
    assert delays[:7] == [60, 120, 240, 480, 960, 1920, 3600]
    assert max(delays) == 3600
    [row] = _rows(factory)
    assert row.status == "failed" and row.sent_at is None
    assert row.attempts > settings.outbox_max_attempts
    assert now - row.created_at >= timedelta(days=1)  # failed only when a day old

    # A failed row is never tried again, even once the server is back.
    fake_smtp.down = False
    assert send_outbox(factory, notifier, now=now + timedelta(days=2), settings=settings) == 0
    assert fake_smtp.delivered == []


def test_an_smtp_outage_of_hours_loses_nothing(
    factory: sessionmaker[Session], settings: Settings, fake_smtp: type[FakeSmtp]
) -> None:
    """Review Focus 5: SMTP down at 07:00 for two hours, then back: the summary still arrives."""
    _queue(factory, ["a@example.com"], dedupe_key="summary:2026-12-01")
    notifier = SmtpNotifier(settings, smtp_class=fake_smtp)
    fake_smtp.down = True
    start = utcnow()
    now = start
    while now - start < timedelta(hours=2):
        assert send_outbox(factory, notifier, now=now, settings=settings) == 0
        [row] = _rows(factory)
        assert row.status == "pending"
        now = row.next_attempt_at

    fake_smtp.down = False
    assert send_outbox(factory, notifier, now=now, settings=settings) == 1
    assert [m["To"] for m in fake_smtp.delivered] == ["a@example.com"]
    assert _rows(factory)[0].status == "sent"


def test_a_message_level_failure_fails_after_max_attempts(
    factory: sessionmaker[Session], settings: Settings
) -> None:
    _queue(factory, ["bad@example.com"])

    class Refuses(MemoryNotifier):
        def send(self, to: Sequence[str], subject: str, body: str) -> None:
            raise smtplib.SMTPRecipientsRefused({to[0]: (550, b"mailbox bad@example.com unknown")})

    now = utcnow()
    for _ in range(settings.outbox_max_attempts):
        send_outbox(factory, Refuses(), now=now, settings=settings)
        now = _rows(factory)[0].next_attempt_at
    [row] = _rows(factory)
    assert (row.status, row.attempts) == ("failed", settings.outbox_max_attempts)
    assert row.last_error == "SMTPRecipientsRefused: 550"  # the code, not the server's text


def test_server_failure_pauses_the_outbox_step(
    factory: sessionmaker[Session], settings: Settings
) -> None:
    _queue(factory, ["a@example.com", "b@example.com"])
    pause = OutboxPause()

    class Down(MemoryNotifier):
        def send(self, to: Sequence[str], subject: str, body: str) -> None:
            raise TimeoutError("timed out")

    now = utcnow()
    assert send_outbox(factory, Down(), now=now, settings=settings, pause=pause) == 0
    assert pause.active(now)

    # While paused, the step returns at once: no connection, no attempt counted.
    notifier = MemoryNotifier()
    soon = now + timedelta(seconds=30)
    assert send_outbox(factory, notifier, now=soon, settings=settings, pause=pause) == 0
    assert notifier.sent == [] and sorted(r.attempts for r in _rows(factory)) == [0, 1]

    # Past the pause the server is probed again; one success clears the breaker.
    later = now + timedelta(minutes=2)
    assert send_outbox(factory, notifier, now=later, settings=settings, pause=pause) == 2
    assert not pause.active(later) and pause.strikes == 0


def test_requeue_failed_resets_the_same_row(
    factory: sessionmaker[Session], settings: Settings
) -> None:
    _queue(factory, ["a@example.com", "b@example.com"], dedupe_key="summary:2026-12-01")
    with factory() as s:
        first, second = s.scalars(select(Outbox).order_by(Outbox.to)).all()
        first.status, first.attempts, first.last_error = "failed", 5, "X"
        second.status = "sent"
        s.commit()
        first_id = first.id
    with factory() as s:
        assert requeue_failed(s, ["not-an-id"]) == 0
        assert requeue_failed(s) == 1
        s.commit()
    [again] = [r for r in _rows(factory) if r.id == first_id]
    assert (again.status, again.attempts, again.last_error) == ("pending", 0, None)
    assert len(_rows(factory)) == 2  # no new row was queued
    notifier = MemoryNotifier()
    assert (
        send_outbox(factory, notifier, now=utcnow() + timedelta(seconds=1), settings=settings) == 1
    )


def test_queue_with_key_as_first_write_does_not_commit_early(
    factory: sessionmaker[Session],
) -> None:
    """SQLite emits no BEGIN before a SAVEPOINT: a savepoint-based insert would commit here."""
    with factory() as s:
        queue_message(s, ["a@example.com"], "[Reno] Hi", "Body", dedupe_key="k1")
        s.rollback()
    assert _rows(factory) == []


def test_non_ascii_address_is_refused(factory: sessionmaker[Session]) -> None:
    with factory() as s, pytest.raises(ValueError):
        queue_message(s, ["j\u00fcrgen@example.com"], "[Reno] Hi", "Body")


def test_no_duplicate_after_smtp_recovers(
    factory: sessionmaker[Session], settings: Settings, fake_smtp: type[FakeSmtp]
) -> None:
    _queue(factory, ["a@example.com", "b@example.com"], dedupe_key="summary:2026-12-01")
    notifier = SmtpNotifier(settings, smtp_class=fake_smtp)
    fake_smtp.down = True
    now = utcnow()
    assert send_outbox(factory, notifier, now=now, settings=settings) == 0

    fake_smtp.down = False
    later = now + timedelta(minutes=5)
    assert send_outbox(factory, notifier, now=later, settings=settings) == 2
    for tick in range(1, 4):
        assert (
            send_outbox(factory, notifier, now=later + timedelta(hours=tick), settings=settings)
            == 0
        )
    # The daily run being retried queues the same summary again: still no second copy.
    _queue(factory, ["a@example.com", "b@example.com"], dedupe_key="summary:2026-12-01")
    assert send_outbox(factory, notifier, now=later + timedelta(days=1), settings=settings) == 0

    assert sorted(m["To"] for m in fake_smtp.delivered) == ["a@example.com", "b@example.com"]


def test_transport_failure_stops_the_batch(
    factory: sessionmaker[Session], settings: Settings
) -> None:
    """A dead or slow server costs one attempt per tick, not one timeout per pending row."""
    _queue(factory, ["a@example.com", "b@example.com", "c@example.com"])
    calls: list[str] = []

    class Down(MemoryNotifier):
        def send(self, to: Sequence[str], subject: str, body: str) -> None:
            calls.append(to[0])
            raise TimeoutError("timed out")

    assert send_outbox(factory, Down(), now=utcnow(), settings=settings) == 0
    assert len(calls) == 1
    assert sorted(r.attempts for r in _rows(factory)) == [0, 0, 1]


def test_rejected_recipient_does_not_stop_the_others(
    factory: sessionmaker[Session], settings: Settings
) -> None:
    _queue(factory, ["bad@example.com", "a@example.com"])

    class Picky(MemoryNotifier):
        def send(self, to: Sequence[str], subject: str, body: str) -> None:
            if to[0] == "bad@example.com":
                raise smtplib.SMTPRecipientsRefused({"bad@example.com": (550, b"no such user")})
            super().send(to, subject, body)

    notifier = Picky()
    assert send_outbox(factory, notifier, now=utcnow(), settings=settings) == 1
    assert [m.to for m in notifier.sent] == [("a@example.com",)]
    statuses = {r.to[0]: (r.status, r.attempts) for r in _rows(factory)}
    assert statuses == {"bad@example.com": ("pending", 1), "a@example.com": ("sent", 1)}


def test_a_row_another_worker_is_sending_is_not_sent_again(
    factory: sessionmaker[Session], settings: Settings
) -> None:
    _queue(factory, ["a@example.com"])
    inner: list[int] = []

    class Reentrant(MemoryNotifier):
        def send(self, to: Sequence[str], subject: str, body: str) -> None:
            # A second worker ticks while this send is in flight.
            inner.append(send_outbox(factory, MemoryNotifier(), now=utcnow(), settings=settings))
            super().send(to, subject, body)

    notifier = Reentrant()
    assert send_outbox(factory, notifier, now=utcnow(), settings=settings) == 1
    assert inner == [0] and len(notifier.sent) == 1


def test_send_outbox_honours_limit(factory: sessionmaker[Session], settings: Settings) -> None:
    _queue(factory, [f"u{i}@example.com" for i in range(5)])
    notifier = MemoryNotifier()
    assert send_outbox(factory, notifier, now=utcnow(), settings=settings, limit=2) == 2
    assert send_outbox(factory, notifier, now=utcnow(), settings=settings, limit=2) == 2
    assert send_outbox(factory, notifier, now=utcnow(), settings=settings, limit=2) == 1


def test_send_outbox_logs_ids_only(
    factory: sessionmaker[Session], settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    _queue(factory, ["secret-person@example.com"], subject="[Reno] Private", body="body-text-x")
    _queue(factory, ["other-person@example.com"], subject="[Reno] Private", body="body-text-x")

    class Flaky(MemoryNotifier):
        def send(self, to: Sequence[str], subject: str, body: str) -> None:
            if to[0].startswith("other"):
                raise smtplib.SMTPRecipientsRefused({to[0]: (550, b"other-person refused")})
            super().send(to, subject, body)

    send_outbox(factory, Flaky(), now=utcnow(), settings=settings)

    ids = [r.id for r in _rows(factory)]
    assert all(i in caplog.text for i in ids)
    for leak in ("person@example.com", "Private", "body-text-x", "refused"):
        assert leak not in caplog.text


@pytest.mark.parametrize("code", [450, 451, 452])
def test_a_temporary_4xx_reply_is_retried_for_a_day_not_five_times(
    factory: sessionmaker[Session], settings: Settings, code: int
) -> None:
    """Greylisting and throttling answer 4xx: a burst of summaries at 07:00 must not be lost."""
    _queue(factory, ["a@example.com"])

    class Throttled(MemoryNotifier):
        def send(self, to: Sequence[str], subject: str, body: str) -> None:
            raise smtplib.SMTPDataError(code, b"try again later")

    now = utcnow()
    for _ in range(settings.outbox_max_attempts + 3):
        send_outbox(factory, Throttled(), now=now, settings=settings)
        [row] = _rows(factory)
        assert row.status == "pending"
        now = row.next_attempt_at
    assert row.attempts == settings.outbox_max_attempts + 3

    # Permanent 5xx replies still fail after the attempt limit.
    class Refused(MemoryNotifier):
        def send(self, to: Sequence[str], subject: str, body: str) -> None:
            raise smtplib.SMTPDataError(554, b"rejected")

    _queue(factory, ["b@example.com"])
    now = utcnow()
    for _ in range(settings.outbox_max_attempts):
        send_outbox(factory, Refused(), now=now, settings=settings)
        now = max(r.next_attempt_at for r in _rows(factory) if r.to == ["b@example.com"])
    assert [r.status for r in _rows(factory) if r.to == ["b@example.com"]] == ["failed"]


def test_requeue_restarts_the_give_up_clock(
    factory: sessionmaker[Session], settings: Settings
) -> None:
    _queue(factory, ["a@example.com"])
    with factory() as s:
        row = s.scalars(select(Outbox)).one()
        row.status, row.created_at = "failed", utcnow() - timedelta(days=3)
        s.commit()
    with factory() as s:
        assert requeue_failed(s) == 1
        s.commit()
    [row] = _rows(factory)
    assert utcnow() - row.created_at < timedelta(minutes=1)
