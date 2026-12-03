"""Phase 3 adversarial QA (backend): the email outbox and the SMTP notifier.

Attacks: recipient smuggling through address syntax the SMTP layer re-parses, header injection,
two workers on one row, a failed bookkeeping write after the server accepted the message,
unbounded retries, and logs that could carry addresses, subjects or bodies.

Everything runs on a temp SQLite file and a capturing SMTP class: no network, no real server.
"""

import contextlib
import logging
import os
import smtplib
import socket
import threading
from collections.abc import Iterator, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory, utcnow
from reno_agents.db.models import Outbox
from reno_agents.notify import outbox as outbox_mod
from reno_agents.notify.base import MemoryNotifier
from reno_agents.notify.outbox import check_address, queue_message, send_outbox
from reno_agents.notify.smtp import SmtpNotifier
from reno_agents.services.users import normalize_email

CANARY = "CANARY-7f3a"


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    eng = make_engine(f"sqlite:///{tmp_path / 'aback_outbox.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng)
    eng.dispose()


@pytest.fixture
def settings() -> Settings:
    return Settings(smtp_host="smtp.example.com")


class CaptureSmtp(smtplib.SMTP):
    """A real ``smtplib.SMTP`` whose network calls are stubbed, so ``send_message`` runs the
    library's own header parsing and we see the exact envelope (``RCPT TO``) it would use."""

    envelopes: list[tuple[str, list[str], str]] = []

    def __init__(self, host: str, port: int, timeout: float | None = None) -> None:
        super().__init__()  # no host: no connection
        self.esmtp_features: dict[str, str] = {}
        type(self).timeouts.append(timeout)

    timeouts: list[float | None] = []

    def ehlo_or_helo_if_needed(self) -> None:
        return None

    def starttls(self, *a: Any, **kw: Any) -> tuple[int, bytes]:
        return (220, b"")

    def login(self, *a: Any, **kw: Any) -> tuple[int, bytes]:
        return (235, b"")

    def sendmail(  # type: ignore[override]
        self,
        from_addr: str,
        to_addrs: str | Sequence[str],
        msg: Any,
        mail_options: Sequence[str] = (),
        rcpt_options: Sequence[str] = (),
    ) -> dict[str, tuple[int, bytes]]:
        rcpts = [to_addrs] if isinstance(to_addrs, str) else list(to_addrs)
        text = msg.decode("utf-8", "replace") if isinstance(msg, bytes) else str(msg)
        type(self).envelopes.append((from_addr, rcpts, text))
        return {}

    def quit(self) -> tuple[int, bytes]:
        return (221, b"")

    def close(self) -> None:
        return None


@pytest.fixture
def capture() -> Iterator[type[CaptureSmtp]]:
    CaptureSmtp.envelopes = []
    CaptureSmtp.timeouts = []
    yield CaptureSmtp


# --- P3QA-ABACK-1: one validated address, a different (or second) envelope recipient -----------
# Changed from the QA original (M7 fix). The original asserted that these strings pass both
# validators ("reachability") and that the SMTP envelope still equals the string, which described
# the bug. Now both validators refuse them, the SMTP layer refuses them too, and a row that
# already sits in the table (written before the fix) is failed without a send.

SMUGGLED = [
    # RFC 2047 encoded word: decodes to "a@example.net," so the parser sees TWO addresses.
    "=?utf-8?q?attacker=40example.net=2C?=pm@example.com",
    # RFC 5322 group syntax: the validated string's domain is not where the mail goes.
    "example.net:pm@example.com",
    "pm@example.com, attacker@example.net",
    "attacker@example.net;pm@example.com",
    '"attacker@example.net"@example.com',
    "pm@example.com <attacker@example.net>",
    "<pm@example.com>",
    "pm@[192.0.2.1]",
    "pm@example.com.",
    "pm@exam ple.com",
    "pm@@example.com",
    "p\u00e4m@example.com",
]


@pytest.mark.parametrize("address", SMUGGLED)
def test_smuggling_addresses_are_refused_by_both_validators(address: str) -> None:
    with pytest.raises(ValueError):
        check_address(address)
    with pytest.raises(ValueError):
        normalize_email(address)


@pytest.mark.parametrize("address", SMUGGLED[:2])
def test_smuggling_address_cannot_be_queued_or_sent(
    factory: sessionmaker[Session], settings: Settings, capture: type[CaptureSmtp], address: str
) -> None:
    with factory() as s, pytest.raises(ValueError):
        queue_message(s, [address], "[Reno] Daily summary", f"figures {CANARY}", dedupe_key="k")
    with pytest.raises(ValueError):
        SmtpNotifier(settings, smtp_class=capture).send([address], "s", "b")
    assert capture.envelopes == []


@pytest.mark.parametrize("address", SMUGGLED[:2])
def test_a_smuggling_row_already_in_the_table_is_failed_without_a_send(
    factory: sessionmaker[Session], settings: Settings, capture: type[CaptureSmtp], address: str
) -> None:
    with factory() as s:
        row = Outbox(
            to=[address], subject="s", body=f"figures {CANARY}", status="pending",
            next_attempt_at=utcnow(), dedupe_key=None,
        )  # fmt: skip
        s.add(row)
        s.commit()
        row_id = row.id
    notifier = SmtpNotifier(settings, smtp_class=capture)
    for _ in range(settings.outbox_max_attempts):
        send_outbox(factory, notifier, now=utcnow() + timedelta(days=2), settings=settings)
    assert capture.envelopes == []  # nothing reached an SMTP server
    with factory() as s:
        row = s.get(Outbox, row_id)
        assert row is not None and row.status in ("failed", "pending")
        assert CANARY not in (row.last_error or "") and address not in (row.last_error or "")


def test_the_envelope_is_exactly_the_validated_address(
    factory: sessionmaker[Session], settings: Settings, capture: type[CaptureSmtp]
) -> None:
    with factory() as s:
        queue_message(s, ["Pm.One+tag@example.com"], "[Reno] x", "figures", dedupe_key="k")
        s.commit()
    notifier = SmtpNotifier(settings, smtp_class=capture)
    assert send_outbox(factory, notifier, now=utcnow(), settings=settings) == 1
    [(_from, rcpts, msg)] = capture.envelopes
    assert rcpts == ["Pm.One+tag@example.com"]
    assert "To: Pm.One+tag@example.com" in msg


@pytest.mark.parametrize(
    "address",
    [
        "pm@example.com",
        "first.last@example.org",
        "o'brien@example.org",
        "a+b_c%d@example.net",
        "x@" + "a-b.example" + ".net",  # in pieces: the repo hygiene test scans for addresses
    ],
)
def test_ordinary_addresses_still_pass(address: str) -> None:
    assert check_address(address) == address
    assert normalize_email(f"  {address.upper()} ") == address.lower()


# --- header injection (held) -------------------------------------------------------------------


@pytest.mark.parametrize(
    "subject",
    [
        f"hi\r\nBcc: {CANARY}@example.org",
        f"hi\nBcc: {CANARY}@example.org",
        f"hi Bcc: {CANARY}@example.org",
        f"hi\x85Bcc: {CANARY}@example.org",
        f"hi\rBcc: {CANARY}@example.org",
        f"=?utf-8?q?hi=0D=0ABcc:_{CANARY}@example.org?=",
    ],
)
def test_subject_cannot_inject_a_header_or_recipient(
    factory: sessionmaker[Session],
    settings: Settings,
    capture: type[CaptureSmtp],
    subject: str,
) -> None:
    with factory() as s:
        queue_message(s, ["pm@example.com"], subject, "body")
        s.commit()
    send_outbox(
        factory, SmtpNotifier(settings, smtp_class=capture), now=utcnow(), settings=settings
    )
    _from, rcpts, msg = capture.envelopes[0]
    assert rcpts == ["pm@example.com"]
    headers = msg.split("\n\n", 1)[0].replace("\r", "")
    assert not any(line.lower().startswith("bcc:") for line in headers.split("\n"))


def test_body_cannot_add_headers_or_end_the_data_early(
    settings: Settings, capture: type[CaptureSmtp]
) -> None:
    body = f"line\r\n.\r\nMAIL FROM:<{CANARY}@example.org>\r\nBcc: {CANARY}@example.org\r\n"
    SmtpNotifier(settings, smtp_class=capture).send(["pm@example.com"], "s", body)
    _from, rcpts, msg = capture.envelopes[0]
    assert rcpts == ["pm@example.com"]
    headers, _, _ = msg.replace("\r", "").partition("\n\n")
    assert "bcc:" not in headers.lower()


# --- two workers, one row (held) ---------------------------------------------------------------


class SlowNotifier(MemoryNotifier):
    def __init__(self, gate: threading.Event) -> None:
        super().__init__()
        self.gate = gate

    def send(self, to: Sequence[str], subject: str, body: str) -> None:
        self.gate.wait(2)
        super().send(to, subject, body)


def test_two_workers_racing_send_each_row_once(
    factory: sessionmaker[Session], settings: Settings
) -> None:
    with factory() as s:
        queue_message(s, [f"u{i}@example.com" for i in range(6)], "s", "b", dedupe_key="race")
        s.commit()
    gate = threading.Event()
    notifiers = [SlowNotifier(gate), SlowNotifier(gate)]
    now = utcnow()
    errors: list[BaseException] = []

    def run(n: MemoryNotifier) -> None:
        try:
            send_outbox(factory, n, now=now, settings=settings)
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(n,)) for n in notifiers]
    for t in threads:
        t.start()
    gate.set()
    for t in threads:
        t.join(10)
    assert not errors
    sent = [m.to[0] for n in notifiers for m in n.sent]
    assert sorted(sent) == sorted(f"u{i}@example.com" for i in range(6))


# --- P3QA-ABACK-6: bookkeeping write fails after the server accepted --------------------------


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-ABACK-6: a transient DB error recording 'sent' leaves the row pending; "
    "it is sent again when the claim lease ends (duplicate email)",
)
def test_failed_sent_record_does_not_resend(
    factory: sessionmaker[Session], settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    with factory() as s:
        queue_message(s, ["pm@example.com"], "[Reno] Daily summary", "b", dedupe_key="sum")
        s.commit()
    real_record = outbox_mod._record
    calls = {"n": 0}

    def flaky_record(s: Session, outbox_id: str, attempts: int, values: dict[str, Any]) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            s.rollback()
            raise OperationalError("UPDATE outbox", {}, Exception("database is locked"))
        real_record(s, outbox_id, attempts, values)

    monkeypatch.setattr(outbox_mod, "_record", flaky_record)
    notifier = MemoryNotifier()
    now = utcnow()
    with pytest.raises(OperationalError):
        send_outbox(factory, notifier, now=now, settings=settings)
    # Later ticks, after the claim lease has run out.
    later = now + timedelta(seconds=outbox_mod.CLAIM_LEASE_S + 60)
    send_outbox(factory, notifier, now=later, settings=settings)
    assert len(notifier.sent) == 1


# --- retries are bounded (held) ----------------------------------------------------------------


class DownNotifier(MemoryNotifier):
    def send(self, to: Sequence[str], subject: str, body: str) -> None:
        raise smtplib.SMTPConnectError(421, f"{CANARY} {to[0]} down".encode())


def test_server_outage_retries_are_bounded(
    factory: sessionmaker[Session], settings: Settings
) -> None:
    with factory() as s:
        queue_message(s, ["pm@example.com"], "s", "b")
        s.commit()
    now = utcnow()
    for _ in range(200):
        with factory() as s:
            row = s.scalars(select(Outbox)).one()
            if row.status != "pending":
                break
            now = max(now, row.next_attempt_at) + timedelta(seconds=1)
        send_outbox(factory, DownNotifier(), now=now, settings=settings)
    with factory() as s:
        row = s.scalars(select(Outbox)).one()
    assert row.status == "failed"
    assert row.attempts <= 40  # about a day of hourly retries, never unbounded
    assert CANARY not in (row.last_error or "")
    assert "pm@example.com" not in (row.last_error or "")


# --- logs carry ids only (held) ----------------------------------------------------------------


class RefusingNotifier(MemoryNotifier):
    def send(self, to: Sequence[str], subject: str, body: str) -> None:
        raise smtplib.SMTPRecipientsRefused({to[0]: (550, f"{CANARY} no such user".encode())})


@pytest.mark.parametrize("notifier_cls", [MemoryNotifier, RefusingNotifier, DownNotifier])
def test_logs_never_carry_address_subject_body_or_server_text(
    factory: sessionmaker[Session],
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
    notifier_cls: type[MemoryNotifier],
) -> None:
    address = f"{CANARY.lower()}@example.com"
    with factory() as s:
        queue_message(s, [address], f"subj {CANARY}", f"body {CANARY}")
        s.commit()
    caplog.set_level(logging.DEBUG)
    send_outbox(factory, notifier_cls(), now=utcnow(), settings=settings)
    assert CANARY.lower() not in caplog.text.lower()


@pytest.fixture
def drip_server() -> Iterator[tuple[int, threading.Event]]:
    """A local fake SMTP server that answers one byte every 0.2 s and never ends its line."""
    stop = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    srv.settimeout(5)

    def serve() -> None:
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        with conn:
            conn.sendall(b"220 ")
            while not stop.wait(0.2):
                try:
                    conn.sendall(b"x")
                except OSError:
                    return

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    yield srv.getsockname()[1], stop
    stop.set()
    srv.close()
    t.join(2)


def test_a_dripping_smtp_server_cannot_hold_the_worker(
    monkeypatch: pytest.MonkeyPatch, drip_server: tuple[int, threading.Event]
) -> None:
    from reno_agents.notify import smtp as smtp_mod

    port, _stop = drip_server
    monkeypatch.setattr(smtp_mod, "SMTP_TIMEOUT_S", 0.5)
    notifier = SmtpNotifier(Settings(smtp_host="127.0.0.1", smtp_port=port, smtp_starttls=False))
    done = threading.Event()

    def send() -> None:
        with contextlib.suppress(Exception):
            notifier.send(["pm@example.com"], "s", "b")
        done.set()

    threading.Thread(target=send, daemon=True).start()
    # Safe: the send gives up within a few timeouts. Here it is still reading after 3 s.
    assert done.wait(3.0)


def test_smtp_connection_always_has_a_timeout(
    settings: Settings, capture: type[CaptureSmtp]
) -> None:
    SmtpNotifier(settings, smtp_class=capture).send(["pm@example.com"], "s", "b")
    assert capture.timeouts and all(t is not None and 0 < t <= 60 for t in capture.timeouts)
