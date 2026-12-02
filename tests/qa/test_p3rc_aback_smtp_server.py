"""P3 re-check adversarial QA (backend): a REAL local SMTP-like socket server that stalls, drips or
hangs in each phase, against ``SmtpNotifier`` and the worker's tick.

No network beyond 127.0.0.1. The send deadline is shortened (``SMTP_TIMEOUT_S`` 0.5 s, factor 4 =
2 s) so the attacks run in seconds; the logic under test is unchanged.
"""

import itertools
import os
import socket
import threading
import time
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory, utcnow
from reno_agents.db.models import Job, Outbox
from reno_agents.jobs import worker
from reno_agents.jobs.queue import enqueue
from reno_agents.notify import smtp as smtp_mod
from reno_agents.notify.outbox import queue_message
from reno_agents.notify.smtp import SmtpNotifier

TIMEOUT = 0.5
DEADLINE = 4 * TIMEOUT


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(smtp_mod, "SMTP_TIMEOUT_S", TIMEOUT)


class StallServer:
    """An SMTP server on 127.0.0.1 that misbehaves in the phase named by ``mode``.

    modes: ``silent`` (accepts, never speaks), ``drip_banner``, ``drip_ehlo``, ``drip_mail``,
    ``starttls_hang`` (says 220 to STARTTLS, then nothing), ``drip_data_go`` (the 354 reply),
    ``drip_final`` (the reply to the end of data: message already received), ``hang_final``
    (received, never answered), ``drip_quit``, ``slow_ok`` (every reply 0.25 s late), ``ok``.
    """

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.delivered: list[tuple[str, list[str], bytes]] = []
        self.connections = 0
        self.stop = threading.Event()
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.threads: list[threading.Thread] = []
        t = threading.Thread(target=self._accept, daemon=True)
        t.start()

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

    def _drip(self, conn: socket.socket, text: bytes = b"250 slowly slowly slowly ") -> None:
        for byte in itertools.cycle(text):
            if self.stop.is_set():
                return
            try:
                conn.sendall(bytes([byte]))
            except OSError:
                return
            time.sleep(0.1)

    def _serve(self, conn: socket.socket) -> None:
        mode = self.mode
        rd = conn.makefile("rb")
        mail_from, rcpts = "", []

        def say(line: bytes) -> None:
            if mode == "slow_ok":
                time.sleep(0.25)  # each reply is late, but never later than the 0.5 s timeout
            conn.sendall(line + b"\r\n")

        try:
            if mode == "silent":
                self.stop.wait(30)
                return
            if mode == "drip_banner":
                self._drip(conn, b"220 hello hello ")
                return
            say(b"220 test ESMTP")
            while not self.stop.is_set():
                line = rd.readline()
                if not line:
                    return
                cmd = line.strip().upper()
                if cmd.startswith((b"EHLO", b"HELO")):
                    if mode == "drip_ehlo":
                        self._drip(conn)
                        return
                    say(b"250-test")
                    say(b"250 STARTTLS" if mode == "starttls_hang" else b"250 OK")
                elif cmd.startswith(b"STARTTLS"):
                    say(b"220 go ahead")
                    self.stop.wait(30)
                    return
                elif cmd.startswith(b"MAIL"):
                    if mode == "drip_mail":
                        self._drip(conn)
                        return
                    mail_from = line.decode("latin-1").strip()
                    say(b"250 OK")
                elif cmd.startswith(b"RCPT"):
                    rcpts.append(line.decode("latin-1").strip())
                    say(b"250 OK")
                elif cmd.startswith(b"DATA"):
                    if mode == "drip_data_go":
                        self._drip(conn, b"354 go ")
                        return
                    say(b"354 end with .")
                    data = b""
                    while True:
                        row = rd.readline()
                        if not row or row == b".\r\n":
                            break
                        data += row
                    self.delivered.append((mail_from, list(rcpts), data))
                    if mode == "drip_final":
                        self._drip(conn)
                        return
                    if mode == "hang_final":
                        self.stop.wait(30)
                        return
                    say(b"250 queued")
                    mail_from, rcpts = "", []
                elif cmd.startswith(b"QUIT"):
                    if mode == "drip_quit":
                        self._drip(conn, b"221 bye bye bye ")
                        return
                    say(b"221 bye")
                    return
                elif cmd.startswith(b"RSET") or cmd.startswith(b"NOOP"):
                    say(b"250 OK")
                else:
                    say(b"502 no")
        except OSError:
            return
        finally:
            with contextlib_suppress():
                conn.close()


class contextlib_suppress:  # tiny local suppress(): keeps the server class self-contained
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> bool:
        return True


@pytest.fixture
def server(request: pytest.FixtureRequest) -> Iterator[StallServer]:
    srv = StallServer(request.param)
    yield srv
    srv.close()


def _notifier(port: int, *, starttls: bool = False) -> SmtpNotifier:
    return SmtpNotifier(Settings(smtp_host="127.0.0.1", smtp_port=port, smtp_starttls=starttls))


def _timed_send(n: SmtpNotifier) -> tuple[float, BaseException | None]:
    start = time.monotonic()
    try:
        n.send(["pm@example.com"], "subject", "body")
    except BaseException as exc:  # noqa: BLE001 - the attack records whatever comes out
        return time.monotonic() - start, exc
    return time.monotonic() - start, None


# --- every phase is bounded by the deadline ------------------------------------------------------


@pytest.mark.parametrize(
    ("server", "starttls"),
    [
        ("silent", False),
        ("drip_banner", False),
        ("drip_ehlo", False),
        ("drip_mail", False),
        ("starttls_hang", True),
        ("drip_data_go", False),
        ("hang_final", False),
    ],
    indirect=["server"],
)
def test_a_stalling_server_cannot_hold_a_send_past_the_deadline(
    server: StallServer, starttls: bool
) -> None:
    elapsed, exc = _timed_send(_notifier(server.port, starttls=starttls))
    assert exc is not None, "a send that never completed must raise (it is retried later)"
    assert elapsed < DEADLINE + 2.0, f"{server.mode}: send held {elapsed:.1f}s, limit {DEADLINE}s"
    assert isinstance(exc, (TimeoutError, OSError)), repr(exc)


@pytest.mark.parametrize("server", ["drip_final"], indirect=True)
def test_a_dripped_final_reply_is_cut_at_the_deadline_and_read_as_what_arrived(
    server: StallServer,
) -> None:
    """Observation (Low): cutting the socket mid-line leaves a partial ``250 ...`` that smtplib
    reads as a complete 250. Here the message was received, so "sent" is right; the point is that
    the deadline is what ends it, and the message is delivered exactly once."""
    elapsed, exc = _timed_send(_notifier(server.port))
    assert elapsed < DEADLINE + 2.0
    assert len(server.delivered) == 1
    assert exc is None


@pytest.mark.parametrize("server", ["drip_quit"], indirect=True)
def test_a_dripping_goodbye_neither_holds_nor_fails_a_send(server: StallServer) -> None:
    elapsed, exc = _timed_send(_notifier(server.port))
    assert exc is None, repr(exc)  # accepted already: must not be reported as a failure
    assert elapsed < DEADLINE + 2.0
    assert len(server.delivered) == 1


@pytest.mark.parametrize("server", ["ok"], indirect=True)
def test_the_envelope_is_the_validated_address_and_the_configured_sender(
    server: StallServer,
) -> None:
    n = SmtpNotifier(
        Settings(
            smtp_host="127.0.0.1",
            smtp_port=server.port,
            smtp_starttls=False,
            smtp_from="Reno <ops@example.com>",
        )
    )
    n.send(["O'Brien+x%y@Example.COM"], "s", "b")
    mail, rcpts, data = server.delivered[0]
    assert [r.lower() for r in rcpts] == ["rcpt to:<o'brien+x%y@example.com>"]
    assert rcpts[0].endswith("<O'Brien+x%y@Example.COM>")
    assert mail.lower().startswith("mail from:<ops@example.com>")
    assert b"\r\nTo: O'Brien+x%y@Example.COM\r\n" in data


@pytest.mark.parametrize("server", ["ok"], indirect=True)
@pytest.mark.parametrize(
    "evil",
    [
        "=?utf-8?q?a=40evil.example=2C?=pm@example.com",
        "evil.example:pm@example.com",
        "pm@example.com,evil@evil.example",
        "pm@example.com\r\nBcc: evil@evil.example",
        "pm@example.com>\r\nRCPT TO:<evil@evil.example",
        '"pm@example.com"@evil.example',
        "pm@example.com (evil@evil.example)",
        "pm@example.com;evil@evil.example",
        "pm@[127.0.0.1]",
        "pm@evil.example\x00@example.com",
        "pm@example.com Bcc: evil@evil.example",
        "pm@examKle.com",
        "pm@example.com%0d%0aRCPT TO:<evil@evil.example>",
    ],
)
def test_recipient_smuggling_never_reaches_the_wire(server: StallServer, evil: str) -> None:
    n = _notifier(server.port)
    with pytest.raises((ValueError, TypeError)):
        n.send([evil], "s", "b")
    assert server.connections == 0  # refused before a connection was even opened
    assert server.delivered == []


# --- the worker keeps running jobs while the mail server stalls ---------------------------------


def _ctx(notifier: SmtpNotifier, settings: Settings) -> worker.WorkerContext:
    return worker.WorkerContext(
        settings=settings,
        store=None,  # type: ignore[arg-type]
        ref=None,  # type: ignore[arg-type]
        notifier=notifier,
        today=lambda: date(2026, 12, 2),
    )


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    eng = make_engine(f"sqlite:///{tmp_path / 'smtp_worker.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng, lazy=True)
    eng.dispose()


@pytest.mark.parametrize("server", ["drip_ehlo"], indirect=True)
def test_the_worker_still_runs_jobs_and_a_stalled_server_costs_one_deadline_per_pause(
    server: StallServer, factory: sessionmaker[Session]
) -> None:
    saved = dict(worker.HANDLERS)
    try:
        ran: list[str] = []

        @worker.register("rc_probe")
        def probe(s: Session, job: Job, ctx: worker.WorkerContext) -> None:
            ran.append(job.id)

        with factory() as s:
            for i in range(20):  # twenty managers waiting for the daily email
                queue_message(s, [f"pm{i}@example.com"], "daily", "body", dedupe_key="d")
            for _ in range(3):
                enqueue(s, "rc_probe").run_after = utcnow()
            s.commit()
        settings = Settings(smtp_host="127.0.0.1", smtp_port=server.port, smtp_starttls=False)
        ctx = _ctx(_notifier(server.port), settings)
        start = time.monotonic()
        assert worker.run_once(factory, ctx, "w1") is True
        first = time.monotonic() - start
        # One stalled send ends the whole outbox step (server-level failure), not 20 deadlines.
        assert first < DEADLINE + 3.0, f"first tick took {first:.1f}s"
        assert server.connections == 1
        assert len(ran) == 1
        # Next ticks sit the outbox out (circuit breaker) and run the remaining jobs at once.
        start = time.monotonic()
        assert worker.run_once(factory, ctx, "w1") is True
        assert worker.run_once(factory, ctx, "w1") is True
        assert time.monotonic() - start < 2.0
        assert len(ran) == 3
        assert server.connections == 1
    finally:
        worker.HANDLERS.clear()
        worker.HANDLERS.update(saved)


@pytest.mark.parametrize("server", ["ok"], indirect=True)
def test_a_message_the_server_accepted_is_never_sent_twice(
    server: StallServer, factory: sessionmaker[Session]
) -> None:
    with factory() as s:
        queue_message(s, ["pm@example.com"], "daily", "body", dedupe_key="d")
        s.commit()
    settings = Settings(smtp_host="127.0.0.1", smtp_port=server.port, smtp_starttls=False)
    ctx = _ctx(_notifier(server.port), settings)
    for _ in range(3):
        worker.run_once(factory, ctx, "w1")
    assert len(server.delivered) == 1
    with factory() as s:
        assert [o.status for o in s.query(Outbox)] == ["sent"]


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P3RC-ABACK-4: a server that takes the message and then never answers (or drips the "
        "250) makes the notifier raise; the outbox retries and the same message is delivered "
        "again. At-least-once, inherent to SMTP, but nothing limits it to one repeat."
    ),
)
@pytest.mark.parametrize("server", ["hang_final"], indirect=True)
def test_a_server_that_takes_the_message_and_hangs_does_not_cause_a_second_delivery(
    server: StallServer, factory: sessionmaker[Session]
) -> None:
    with factory() as s:
        queue_message(s, ["pm@example.com"], "daily", "body", dedupe_key="d")
        s.commit()
    settings = Settings(smtp_host="127.0.0.1", smtp_port=server.port, smtp_starttls=False)
    ctx = _ctx(_notifier(server.port), settings)
    worker.run_once(factory, ctx, "w1")
    ctx.outbox_pause.reset()
    with factory() as s:  # make the retry due now
        for o in s.query(Outbox):
            o.next_attempt_at = utcnow()
        s.commit()
    worker.run_once(factory, ctx, "w1")
    assert len(server.delivered) == 1


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P3RC-ABACK-11: the deadline bounds one send, not the outbox step. A server that is slow "
        "but never fails (each send just under the deadline) is a success every time, so the "
        "circuit breaker never trips, and one tick sends up to 50 rows in a row before the "
        "worker claims a job: 50 x 120 s = 100 minutes at the real limits."
    ),
)
@pytest.mark.parametrize("server", ["slow_ok"], indirect=True)
def test_a_slow_but_working_mail_server_cannot_starve_the_job_queue(
    server: StallServer, factory: sessionmaker[Session]
) -> None:
    saved = dict(worker.HANDLERS)
    try:
        ran: list[str] = []

        @worker.register("rc_probe2")
        def probe(s: Session, job: Job, ctx: worker.WorkerContext) -> None:
            ran.append(job.id)

        with factory() as s:
            for i in range(8):
                queue_message(s, [f"pm{i}@example.com"], "daily", "body", dedupe_key="d")
            enqueue(s, "rc_probe2").run_after = utcnow()
            s.commit()
        settings = Settings(smtp_host="127.0.0.1", smtp_port=server.port, smtp_starttls=False)
        ctx = _ctx(_notifier(server.port), settings)
        start = time.monotonic()
        assert worker.run_once(factory, ctx, "w1") is True
        waited = time.monotonic() - start
        assert ran, "the job was not run"
        assert waited < 2 * DEADLINE, f"the job waited {waited:.1f}s behind the outbox"
    finally:
        worker.HANDLERS.clear()
        worker.HANDLERS.update(saved)
