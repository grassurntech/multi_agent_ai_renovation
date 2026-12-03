"""Confirm run on d94735f: new attacks on the reworked send deadline and outbox classification.

Real TLS on 127.0.0.1 with certificates made at test time (``p3tls_adv_support``).
"""

import binascii
import contextlib
import os
import smtplib
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from p3tls_adv_support import MailServer, Pki, Script
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory, utcnow
from reno_agents.db.models import Outbox
from reno_agents.notify import smtp as smtp_mod
from reno_agents.notify.outbox import OutboxPause, queue_message, send_outbox
from reno_agents.notify.smtp import SmtpNotifier

pytest.importorskip("cryptography")


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture(scope="module")
def pki(tmp_path_factory: pytest.TempPathFactory) -> Pki:
    return Pki(tmp_path_factory.mktemp("pki-confirm"))


@pytest.fixture(scope="module")
def leaf(pki: Pki) -> Path:
    return pki.leaf(("localhost",))


@pytest.fixture(autouse=True)
def _trust(pki: Pki, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(pki.ca_file))


MODES = ("plain", "starttls", "implicit")


class Hostile:
    """One-connection server: speaks SMTP up to ``phase``, then runs ``then`` on the live socket."""

    def __init__(
        self, leaf: Path, mode: str, phase: str, then: Callable[[socket.socket, Any], None]
    ) -> None:
        self.mode, self.phase, self.then = mode, phase, then
        self.stop = threading.Event()
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(leaf)
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self) -> None:
        self.stop.set()
        self.srv.close()

    def _serve(self) -> None:
        try:
            conn, _ = self.srv.accept()
            conn.settimeout(15)
            if self.mode == "implicit":
                conn = self.ctx.wrap_socket(conn, server_side=True)
            if self.phase == "banner":
                self.then(conn, self.stop)
                return
            conn.sendall(b"220 hi\r\n")
            reader = conn.makefile("rb")
            offer = self.mode == "starttls"
            while line := reader.readline():
                verb = line[:4].upper()
                if verb == b"EHLO":
                    if self.phase == "ehlo" and not offer:
                        break
                    extra = b"250-STARTTLS\r\n" if offer else b""
                    conn.sendall(b"250-x\r\n" + extra + b"250 ok\r\n")
                elif verb == b"STAR":
                    conn.sendall(b"220 go\r\n")
                    conn = self.ctx.wrap_socket(conn, server_side=True)
                    reader = conn.makefile("rb")
                    offer = False
                elif verb == b"DATA":
                    conn.sendall(b"354 go\r\n")
                    break
                else:
                    conn.sendall(b"250 ok\r\n")
            self.then(conn, self.stop)
        except (OSError, ValueError):
            return


def _flood(conn: socket.socket, stop: threading.Event) -> None:
    chunk = (b"250-" + b"A" * 200 + b"\r\n") * 100
    first = (b"220-" + b"A" * 200 + b"\r\n") * 100
    end = time.monotonic() + 12
    conn.sendall(first)
    while not stop.is_set() and time.monotonic() < end:
        conn.sendall(chunk if conn.fileno() >= 0 else b"")


def _stop_reading(conn: socket.socket, stop: threading.Event) -> None:
    stop.wait(12)


def _notifier(port: int, mode: str, monkeypatch: pytest.MonkeyPatch, **kw: Any) -> SmtpNotifier:
    if mode == "implicit":
        monkeypatch.setattr(smtp_mod, "IMPLICIT_TLS_PORT", port)
    base: dict[str, Any] = {
        "smtp_host": "localhost",
        "smtp_port": port,
        "smtp_starttls": mode != "plain",
    }
    return SmtpNotifier(Settings(**(base | kw)))


def _limits(monkeypatch: pytest.MonkeyPatch, *, socket_s: float, deadline_s: float) -> None:
    monkeypatch.setattr(smtp_mod, "SMTP_TIMEOUT_S", socket_s)
    monkeypatch.setattr(smtp_mod, "SEND_DEADLINE_FACTOR", deadline_s / socket_s)


def _timed(notifier: SmtpNotifier, body: str = "Body") -> tuple[float, BaseException | None]:
    started = time.monotonic()
    try:
        notifier.send(["pm@example.com"], "[Reno] Hi", body)
    except Exception as exc:
        return time.monotonic() - started, exc
    return time.monotonic() - started, None


def _watchers() -> int:
    return sum("(_watch)" in t.name for t in threading.enumerate())


# --- the cut no longer closes: does shutting down alone still stop every kind of block? ---------


@pytest.mark.parametrize("mode", MODES)
def test_a_send_blocked_writing_the_body_is_cut(
    mode: str, leaf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limits(monkeypatch, socket_s=20, deadline_s=2)  # the socket timeout cannot save it
    server = Hostile(leaf, mode, "data", _stop_reading)
    elapsed, exc = _timed(_notifier(server.port, mode, monkeypatch), ("x" * 70 + "\n") * 150_000)
    server.close()
    assert isinstance(exc, TimeoutError) and elapsed < 3.5, (elapsed, exc)


@pytest.mark.parametrize(
    ("mode", "phase"), [("plain", "banner"), ("implicit", "banner"), ("starttls", "data")]
)
def test_a_server_flooding_replies_is_cut(
    mode: str, phase: str, leaf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Data keeps arriving while the connection is shut down; the reader must still stop."""
    _limits(monkeypatch, socket_s=20, deadline_s=1)
    server = Hostile(leaf, mode, phase, _flood)
    elapsed, exc = _timed(_notifier(server.port, mode, monkeypatch))
    server.close()
    assert exc is not None and elapsed < 3.0, (elapsed, exc)


@pytest.mark.parametrize("mode", ["starttls", "implicit"])
def test_a_deadline_swept_across_connect_and_handshake_always_ends_the_send(
    mode: str, leaf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """40 deadlines from 1 ms to 350 ms against a 200 ms handshake, then a drip inside TLS. No run
    may outlive the handshake by much, deliver, or leave a watcher thread behind."""
    bad = []
    for i in range(40):
        deadline = 0.001 + i * 0.009
        _limits(monkeypatch, socket_s=3, deadline_s=deadline)
        script = Script(implicit=mode == "implicit", handshake_delay=0.2, tls_ehlo_drip=5)
        server = MailServer(leaf, script)
        elapsed, exc = _timed(_notifier(server.port, mode, monkeypatch))
        server.close()
        if not isinstance(exc, TimeoutError) or elapsed > 1.2 or server.delivered:
            bad.append((round(deadline, 3), round(elapsed, 2), exc, server.delivered))
    time.sleep(0.3)
    assert not bad, bad
    assert _watchers() == 0


def test_watcher_threads_end_with_their_send(leaf: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for script in (Script(), Script(offer_starttls=False), Script(starttls_delay=5)):
        _limits(monkeypatch, socket_s=3, deadline_s=0.3)
        for _ in range(5):
            server = MailServer(leaf, script)
            _timed(_notifier(server.port, "starttls", monkeypatch))
            server.close()
    time.sleep(0.3)
    assert _watchers() == 0


@pytest.mark.parametrize("mode", ["starttls", "implicit"])
def test_a_dripping_handshake_adds_at_most_one_socket_timeout(
    mode: str, leaf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one phase the cut cannot reach under STARTTLS, with the deadline already past."""

    def drip(conn: socket.socket, stop: threading.Event) -> None:
        conn.recv(4096)  # the ClientHello
        conn.sendall(b"\x16\x03\x03\x40\x00")
        end = time.monotonic() + 10
        while not stop.is_set() and time.monotonic() < end:
            conn.sendall(b"\x00")
            time.sleep(0.1)

    class Raw(Hostile):
        def _serve(self) -> None:
            try:
                conn, _ = self.srv.accept()
                conn.settimeout(15)
                if self.mode == "starttls":
                    conn.sendall(b"220 hi\r\n")
                    conn.recv(1024)
                    conn.sendall(b"250-x\r\n250 STARTTLS\r\n")
                    conn.recv(1024)
                    conn.sendall(b"220 go\r\n")
                self.then(conn, self.stop)
            except OSError:
                return

    _limits(monkeypatch, socket_s=1.5, deadline_s=0.5)
    server = Raw(leaf, mode, "", drip)
    elapsed, exc = _timed(_notifier(server.port, mode, monkeypatch))
    server.close()
    assert isinstance(exc, TimeoutError) and elapsed < 2.5, (elapsed, exc)


# --- the outbox's reading of failures -----------------------------------------------------------


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    eng = make_engine(f"sqlite:///{tmp_path / 'outbox.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng, lazy=True)
    eng.dispose()


def _queue(factory: sessionmaker[Session], n: int) -> None:
    for i in range(n):
        with factory() as s:
            queue_message(s, [f"p{i}@example.com"], "[Reno] Hi", "Body")
            s.commit()


def _rows(factory: sessionmaker[Session]) -> list[Outbox]:
    with factory() as s:
        return list(s.scalars(select(Outbox).order_by(Outbox.created_at, Outbox.id)))


@pytest.mark.parametrize(
    "kind",
    [
        ssl.SSLError,
        ssl.SSLEOFError,
        ssl.SSLZeroReturnError,
        ssl.SSLWantReadError,
        ssl.SSLSyscallError,
        ssl.SSLCertVerificationError,
        ssl.CertificateError,
    ],
)
def test_every_tls_error_stops_the_batch_and_pauses(
    kind: type[Exception], factory: sessionmaker[Session]
) -> None:
    calls = []

    class Broken:
        def send(self, to: Sequence[str], subject: str, body: str) -> None:
            calls.append(to)
            raise kind("planted")

    _queue(factory, 3)
    pause = OutboxPause()
    send_outbox(
        factory,
        Broken(),
        now=utcnow(),
        settings=Settings(outbox_max_attempts=1),
        pause=pause,
    )
    assert (len(calls), pause.strikes) == (1, 1)
    assert [r.status for r in _rows(factory)] == ["pending"] * 3


@pytest.mark.parametrize(
    "exc",
    [
        smtplib.SMTPRecipientsRefused({"p@example.com": (550, b"no")}),
        smtplib.SMTPDataError(554, b"no"),
        ValueError("invalid recipient address"),
        UnicodeError("bad"),
    ],
    ids=["refused", "data", "value", "unicode"],
)
def test_real_message_faults_still_fail_only_their_row(
    exc: Exception, factory: sessionmaker[Session]
) -> None:
    class FirstBad:
        def send(self, to: Sequence[str], subject: str, body: str) -> None:
            if list(to) == ["p0@example.com"]:
                raise exc

    _queue(factory, 3)
    pause = OutboxPause()
    send_outbox(
        factory,
        FirstBad(),
        now=utcnow(),
        settings=Settings(outbox_max_attempts=1),
        pause=pause,
    )
    assert [r.status for r in _rows(factory)] == ["failed", "sent", "sent"]


def test_one_row_that_always_breaks_tls_delays_but_does_not_starve_the_rest(
    factory: sessionmaker[Session],
) -> None:
    sent_at: dict[str, int] = {}
    minute = 0

    class Poison:
        def send(self, to: Sequence[str], subject: str, body: str) -> None:
            if list(to) == ["p0@example.com"]:
                raise ssl.SSLEOFError("planted")
            sent_at[to[0]] = minute

    _queue(factory, 3)
    pause, start = OutboxPause(), utcnow()
    for minute in range(120):
        send_outbox(
            factory,
            Poison(),
            now=start + timedelta(minutes=minute, seconds=1),
            settings=Settings(),
            pause=pause,
        )
    assert len(sent_at) == 2 and max(sent_at.values()) <= 60, sent_at


def test_a_certificate_outage_is_probed_rarely_and_everything_goes_out_after_the_fix(
    pki: Pki, leaf: Path, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = MailServer(pki.leaf(("localhost",), expired=True))
    good = MailServer(leaf)
    _queue(factory, 5)
    pause, start = OutboxPause(), utcnow()
    settings = Settings()
    for minute in range(20 * 60):  # twenty hours of one-minute ticks
        send_outbox(
            factory,
            _notifier(bad.port, "starttls", monkeypatch),
            now=start + timedelta(minutes=minute, seconds=1),
            settings=settings,
            pause=pause,
        )
    assert [r.status for r in _rows(factory)] == ["pending"] * 5
    assert bad.connections <= 100, bad.connections
    for minute in range(20 * 60, 22 * 60):
        send_outbox(
            factory,
            _notifier(good.port, "starttls", monkeypatch),
            now=start + timedelta(minutes=minute, seconds=1),
            settings=settings,
            pause=pause,
        )
    bad.close()
    good.close()
    assert [r.status for r in _rows(factory)] == ["sent"] * 5 and good.delivered == 5


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P3TLS-6 (Low, older than this change; same family as P3TLS-3 / TD-029): a broken CRAM-MD5 "
        "challenge raises binascii.Error, a ValueError, so a login fault burns the queue."
    ),
)
def test_a_broken_login_challenge_is_not_a_bad_message(
    leaf: Path, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    class BadChallenge(MailServer):
        def _talk(self, conn: socket.socket, *, secure: bool, greet: bool) -> bool:
            if not secure:
                return super()._talk(conn, secure=secure, greet=greet)
            reader = conn.makefile("rb")
            while line := reader.readline():
                if line[:4].upper() == b"EHLO":
                    conn.sendall(b"250-x\r\n250 AUTH CRAM-MD5\r\n")
                else:
                    conn.sendall(b"334 abc\r\n")
            return False

    server = BadChallenge(leaf)
    notifier = _notifier(
        server.port, "starttls", monkeypatch, smtp_user="reno", smtp_password="pw-example"
    )
    with contextlib.suppress(binascii.Error):
        notifier.send(["a@example.com"], "s", "b")
    _queue(factory, 3)
    send_outbox(factory, notifier, now=utcnow(), settings=Settings(outbox_max_attempts=1))
    server.close()
    assert [r.status for r in _rows(factory)].count("failed") == 0


# --- the limit after a STARTTLS handshake that outlived it ----------------------------------------


def test_nothing_is_logged_in_or_sent_once_the_limit_passed_during_starttls(
    leaf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    late = []
    for _ in range(10):
        _limits(monkeypatch, socket_s=2, deadline_s=0.2)
        server = MailServer(leaf, Script(handshake_delay=0.4))
        notifier = _notifier(
            server.port, "starttls", monkeypatch, smtp_user="reno", smtp_password="pw-example"
        )
        _, exc = _timed(notifier)
        time.sleep(0.1)
        if any(line.startswith(b"AUTH") for line in server.secure) or server.delivered:
            late.append((type(exc).__name__, server.delivered))
        server.close()
    assert not late, f"{len(late)}/10 runs logged in after the limit: {late}"
