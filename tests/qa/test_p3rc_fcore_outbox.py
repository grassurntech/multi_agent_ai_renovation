"""P3 re-check, core: the outbox and SMTP sender with the strict address rule, over a real socket.

A tiny SMTP server on 127.0.0.1 stands in for the mail server (no real credentials, no network).
"""

import socket
import threading
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory, utcnow
from reno_agents.db.models import Outbox
from reno_agents.notify import smtp as smtp_module
from reno_agents.notify.outbox import OutboxPause, backoff, queue_message, send_outbox
from reno_agents.notify.smtp import SmtpNotifier


class MiniSmtp:
    """One-connection-at-a-time SMTP server. ``mode`` picks how it misbehaves."""

    def __init__(self, mode: str = "ok") -> None:
        self.mode = mode
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port: int = self.sock.getsockname()[1]
        self.mails: list[tuple[str, list[str], str]] = []
        self.connections = 0
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.stop.set()
        self.sock.close()

    def _accept(self) -> None:
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        try:
            if self.mode == "silent":
                time.sleep(60)
                return
            if self.mode == "drip":  # a banner that never finishes: one byte every 0.2 s
                while not self.stop.is_set():
                    conn.sendall(b"2")
                    time.sleep(0.2)
                return
            f = conn.makefile("rwb")
            conn.sendall(b"220 mini ESMTP\r\n")
            sender, rcpts, data = "", [], ""
            while True:
                line = f.readline()
                if not line:
                    return
                cmd = line.decode("latin-1").strip()
                up = cmd.upper()
                if up.startswith("EHLO") or up.startswith("HELO"):
                    conn.sendall(b"250 mini\r\n")
                elif up.startswith("MAIL FROM:"):
                    sender, rcpts = cmd[10:].strip(), []
                    conn.sendall(b"250 ok\r\n")
                elif up.startswith("RCPT TO:"):
                    rcpts.append(cmd[8:].strip())
                    conn.sendall(b"250 ok\r\n")
                elif up == "DATA":
                    conn.sendall(b"354 go\r\n")
                    buf = []
                    while True:
                        ln = f.readline()
                        if ln in (b".\r\n", b""):
                            break
                        buf.append(ln.decode("utf-8", "replace"))
                    data = "".join(buf)
                    self.mails.append((sender, list(rcpts), data))
                    if self.mode == "no_reply_after_data":
                        time.sleep(60)
                        return
                    conn.sendall(b"250 queued\r\n")
                elif up == "QUIT":
                    conn.sendall(b"221 bye\r\n")
                    return
                else:
                    conn.sendall(b"250 ok\r\n")
        except OSError:
            return
        finally:
            conn.close()


@pytest.fixture
def server() -> Iterator[MiniSmtp]:
    s = MiniSmtp()
    yield s
    s.close()


def _settings(port: int, **kw: Any) -> Settings:
    return Settings(smtp_host="127.0.0.1", smtp_port=port, smtp_starttls=False, **kw)


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    eng = make_engine(f"sqlite:///{tmp_path / 'outbox.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng, lazy=True)
    eng.dispose()


def test_one_message_to_one_recipient_over_a_real_socket(server: MiniSmtp) -> None:
    SmtpNotifier(_settings(server.port)).send(
        ["a@example.com", "b@example.org"], "[Reno] Hi", "Body\n"
    )
    assert [m[1] for m in server.mails] == [["<a@example.com>"], ["<b@example.org>"]]
    for _sender, _rcpts, data in server.mails:
        assert "Cc:" not in data and "Bcc:" not in data
    assert "To: a@example.com" in server.mails[0][2]
    assert "b@example.org" not in server.mails[0][2]


def test_a_banner_dripped_for_ever_is_cut_at_the_send_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    srv = MiniSmtp("drip")
    monkeypatch.setattr(smtp_module, "SMTP_TIMEOUT_S", 0.5)  # deadline: 4 x 0.5 = 2 s
    try:
        t0 = time.monotonic()
        with pytest.raises(TimeoutError):
            SmtpNotifier(_settings(srv.port)).send(["a@example.com"], "s", "b")
        assert time.monotonic() - t0 < 6
    finally:
        srv.close()


def test_a_silent_server_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    srv = MiniSmtp("silent")
    monkeypatch.setattr(smtp_module, "SMTP_TIMEOUT_S", 0.5)
    try:
        t0 = time.monotonic()
        with pytest.raises((TimeoutError, OSError)):
            SmtpNotifier(_settings(srv.port)).send(["a@example.com"], "s", "b")
        assert time.monotonic() - t0 < 6
    finally:
        srv.close()


def test_connection_refused_is_an_oserror_and_not_a_message_error() -> None:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    with pytest.raises(OSError):
        SmtpNotifier(_settings(port)).send(["a@example.com"], "s", "b")


def test_every_address_the_strict_rule_accepts_is_read_back_as_the_same_single_address() -> None:
    """Random strings over the characters that matter to a mail parser: whatever
    ``strict_address`` lets through must build a message whose To header reads back as exactly
    that address, with that address as the envelope recipient."""
    import random
    import string
    from email.utils import getaddresses

    from reno_agents.emailaddr import strict_address

    notifier = SmtpNotifier(_settings(2525))
    rng = random.Random(7)
    alpha = string.ascii_letters + string.digits + "._%+'!#$&*/^`{|}~-=?:,;<>()[]\"\\ @"
    accepted = 0
    for _ in range(40_000):
        local = "".join(rng.choice(alpha) for _ in range(rng.randint(1, 8)))
        dom = "".join(rng.choice(string.ascii_lowercase + "-.0") for _ in range(rng.randint(1, 12)))
        raw = f"{local}@{dom}.{rng.choice(['com', 'co', 'x', 'io', 'xn--p1ai'])}"
        try:
            addr = strict_address(raw)
        except ValueError:
            continue
        accepted += 1
        msg = notifier._message(addr, "s", "b")
        assert [a for _, a in getaddresses(msg.get_all("To", []))] == [addr]
        assert str(msg["To"]) == addr
    assert accepted > 1000


# --- the outbox with rows the new rule refuses --------------------------------------------------


def _row(factory: sessionmaker[Session], to: list[str], **kw: Any) -> str:
    with factory() as s:
        row = Outbox(to=to, subject="s", body="b", **kw)
        s.add(row)
        s.commit()
        return row.id


def test_legacy_rows_with_refused_addresses_fail_alone_and_do_not_block_the_rest(
    factory: sessionmaker[Session], server: MiniSmtp
) -> None:
    bad = [
        _row(factory, ["pm@localhost"]),
        _row(factory, ["=?utf-8?q?a=40evil.example=2C?=pm@example.com"]),
        _row(factory, ["evil.example:pm@example.com"]),
        _row(factory, ["Name <pm@example.com>"]),
        _row(factory, ["pm@exämple.com"]),
    ]
    good = _row(factory, ["ok@example.com"])
    settings = _settings(server.port, outbox_max_attempts=2)
    notifier = SmtpNotifier(settings)
    pause = OutboxPause()
    now = utcnow()
    assert send_outbox(factory, notifier, now=now, settings=settings, pause=pause) == 1
    assert pause.until is None  # a bad address is not a server failure
    assert [m[1] for m in server.mails] == [["<ok@example.com>"]]
    with factory() as s:
        rows = {r.id: r for r in s.scalars(select(Outbox))}
    assert rows[good].status == "sent"
    for rid in bad:
        assert rows[rid].status == "pending" and rows[rid].attempts == 1
    # the second round (after the backoff) gives up on them for good, still sending nothing
    later = now + backoff(1) + timedelta(seconds=1)
    send_outbox(factory, notifier, now=later, settings=settings, pause=pause)
    with factory() as s:
        rows = {r.id: r for r in s.scalars(select(Outbox))}
    assert all(rows[rid].status == "failed" for rid in bad), {r.status for r in rows.values()}
    assert len(server.mails) == 1
    assert all("example.com" not in (rows[rid].last_error or "") for rid in bad)


def test_two_senders_at_once_send_each_row_once(
    factory: sessionmaker[Session], server: MiniSmtp
) -> None:
    for i in range(12):
        _row(factory, [f"u{i}@example.com"])
    settings = _settings(server.port)
    results: list[int] = []

    def tick() -> None:
        results.append(
            send_outbox(factory, SmtpNotifier(settings), now=utcnow(), settings=settings)
        )

    threads = [threading.Thread(target=tick) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert sum(results) == 12
    assert sorted(m[1][0] for m in server.mails) == sorted(f"<u{i}@example.com>" for i in range(12))
    with factory() as s:
        assert {r.status for r in s.scalars(select(Outbox))} == {"sent"}


def test_a_message_queued_twice_with_one_key_is_sent_once(
    factory: sessionmaker[Session], server: MiniSmtp
) -> None:
    for _ in range(3):
        with factory() as s:
            queue_message(s, ["a@example.com", "A@Example.com", "b@example.com"], "s", "b",
                          dedupe_key="k1")  # fmt: skip
            s.commit()
    settings = _settings(server.port)
    assert send_outbox(factory, SmtpNotifier(settings), now=utcnow(), settings=settings) == 2
    assert sorted(m[1][0] for m in server.mails) == ["<a@example.com>", "<b@example.com>"]


def test_a_server_that_never_answers_after_data_is_retried_and_may_repeat_once(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: when the server took the message but its reply is lost, the row stays pending
    (retry later). That is at-least-once, so exactly one retry, never a tight loop."""
    srv = MiniSmtp("no_reply_after_data")
    monkeypatch.setattr(smtp_module, "SMTP_TIMEOUT_S", 0.5)
    try:
        rid = _row(factory, ["a@example.com"])
        settings = _settings(srv.port)
        pause = OutboxPause()
        now = utcnow()
        send_outbox(factory, SmtpNotifier(settings), now=now, settings=settings, pause=pause)
        # a second tick right away must not send again: pause is on and the row is backed off
        send_outbox(factory, SmtpNotifier(settings), now=now, settings=settings, pause=pause)
        send_outbox(factory, SmtpNotifier(settings), now=now, settings=settings)
        with factory() as s:
            row = s.get(Outbox, rid)
            assert row is not None
            assert row.status == "pending" and row.attempts == 1
            assert row.next_attempt_at > now
        assert len(srv.mails) == 1
    finally:
        srv.close()
