"""Adversarial QA of mail over TLS (commit e0b06a6): real handshakes against a hostile server on
127.0.0.1, with certificates made at test time.

Strict ``xfail`` tests pin open findings (P3TLS-n): they assert the behaviour that should hold.
P3TLS-1, P3TLS-2 and P3TLS-5 are fixed; their tests are plain regression tests now.
"""

import contextlib
import os
import smtplib
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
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

CANARY = "CANARY-7f3a"
SECRET_LINE = f"body {CANARY}"
TIMEOUT = 1.0
DEADLINE = 4 * TIMEOUT


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture(scope="module")
def pki(tmp_path_factory: pytest.TempPathFactory) -> Pki:
    return Pki(tmp_path_factory.mktemp("pki"))


@pytest.fixture(autouse=True)
def _trust(pki: Pki, monkeypatch: pytest.MonkeyPatch) -> None:
    """Trust the throw-away CA the way an operator would: the product's context is untouched."""
    monkeypatch.setenv("SSL_CERT_FILE", str(pki.ca_file))


@pytest.fixture(params=["this-python", "python-3.12"])
def python(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """The second leg makes ``smtplib`` keep the host name only from the constructor."""
    if request.param == "python-3.12":
        connect = smtplib.SMTP.connect
        ssl_socket = smtplib.SMTP_SSL._get_socket

        def old_connect(self: Any, host: str = "localhost", port: int = 0, *a: Any) -> Any:
            self._built_with = getattr(self, "_host", "")
            try:
                return connect(self, host, port, *a)
            finally:
                self._host = self._built_with

        def old_ssl_socket(self: Any, host: str, port: int, timeout: float) -> Any:
            self._host = self._built_with
            return ssl_socket(self, host, port, timeout)

        monkeypatch.setattr(smtplib.SMTP, "connect", old_connect)
        monkeypatch.setattr(smtplib.SMTP_SSL, "_get_socket", old_ssl_socket)
    return str(request.param)


Serve = Callable[..., MailServer]


@pytest.fixture
def serve() -> Iterator[Serve]:
    made: list[MailServer] = []

    def make(
        cert: Path | None, script: Script | None = None, host: str = "127.0.0.1"
    ) -> MailServer:
        made.append(MailServer(cert, script, host))
        return made[-1]

    yield make
    for server in made:
        server.close()


def _notifier(
    server: MailServer, monkeypatch: pytest.MonkeyPatch, host: str = "localhost", **kw: Any
) -> SmtpNotifier:
    if server.script.implicit:
        monkeypatch.setattr(smtp_mod, "IMPLICIT_TLS_PORT", server.port)
    base: dict[str, Any] = {
        "smtp_host": host,
        "smtp_port": server.port,
        "smtp_user": "reno",
        "smtp_password": "pw-" + CANARY,
    }
    return SmtpNotifier(Settings(**(base | kw)))


def _send(notifier: SmtpNotifier) -> None:
    notifier.send(["pm@example.com"], "[Reno] Hi", SECRET_LINE)


def _nothing_sensitive(server: MailServer) -> None:
    """No login, envelope or body reached the server, in clear or inside a bad TLS session."""
    for line in server.clear + server.secure:
        assert line[:4].upper() not in (b"AUTH", b"MAIL", b"RCPT", b"DATA"), line
        assert CANARY.encode() not in line


MODES = pytest.mark.parametrize("implicit", [False, True], ids=["starttls", "implicit-tls"])


# --- certificate and host-name verification (held) ----------------------------------------------


@MODES
@pytest.mark.parametrize(
    ("host", "dns", "ips"),
    [
        ("localhost", ("localhost",), ()),
        ("LOCALHOST", ("localhost",), ()),
        ("127.0.0.1", (), ("127.0.0.1",)),
    ],
    ids=["name", "upper-case", "ipv4-literal"],
)
def test_a_good_certificate_delivers_with_the_login_inside_tls(
    implicit: bool,
    host: str,
    dns: tuple[str, ...],
    ips: tuple[str, ...],
    python: str,
    pki: Pki,
    serve: Serve,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = serve(pki.leaf(dns, ips), Script(implicit=implicit))
    _send(_notifier(server, monkeypatch, host))
    assert server.delivered == 1
    assert any(line.startswith(b"AUTH") for line in server.secure)
    assert all(line[:4].upper() in (b"EHLO", b"STAR") for line in server.clear), server.clear
    assert server.sni == ([None] if host[0].isdigit() else [host])


@MODES
@pytest.mark.parametrize(
    ("host", "leaf"),
    [
        ("localhost", {"dns": ("mail.example.com",)}),
        ("localhost", {"dns": ("localhost",), "expired": True}),
        ("127.0.0.1", {"dns": ("127.0.0.1",)}),  # an address spelt as a DNS name
        ("127.0.0.1", {"dns": ("localhost",)}),
        ("localhost", {"ips": ("127.0.0.1",)}),  # right address, wrong name
        ("127.1", {"ips": ("127.0.0.1",)}),  # short form of the address
        ("2130706433", {"ips": ("127.0.0.1",)}),
        ("localhost", {"dns": ("*",)}),
        ("localhost.", {"dns": ("mail.example.com",)}),
    ],
    ids=[
        "other-name",
        "expired",
        "ip-as-dns-san",
        "ip-without-ip-san",
        "name-with-ip-san",
        "short-ip",
        "integer-ip",
        "bare-wildcard",
        "trailing-dot-wrong-cert",
    ],
)
def test_a_wrong_certificate_gets_no_login_and_no_mail(
    implicit: bool,
    host: str,
    leaf: dict[str, Any],
    python: str,
    pki: Pki,
    serve: Serve,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = serve(pki.leaf(**leaf), Script(implicit=implicit))
    with pytest.raises((ssl.SSLError, ValueError)):
        _send(_notifier(server, monkeypatch, host))
    _nothing_sensitive(server)


@MODES
def test_an_untrusted_issuer_gets_no_login_and_no_mail(
    implicit: bool,
    python: str,
    pki: Pki,
    serve: Serve,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    stranger = Pki(tmp_path)
    server = serve(stranger.leaf(("localhost",)), Script(implicit=implicit))
    with pytest.raises(ssl.SSLCertVerificationError):
        _send(_notifier(server, monkeypatch))
    _nothing_sensitive(server)


@MODES
@pytest.mark.parametrize(
    "host", [".localhost", "localhost..", "localhost:25", "[127.0.0.1]", " localhost", "local host"]
)
def test_an_odd_host_setting_never_sends(
    implicit: bool, host: str, pki: Pki, serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = serve(pki.leaf(("localhost",), ("127.0.0.1",)), Script(implicit=implicit))
    with pytest.raises((OSError, ValueError)):
        _send(_notifier(server, monkeypatch, host))
    _nothing_sensitive(server)


@MODES
def test_ipv6_literal(
    implicit: bool, python: str, pki: Pki, serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    try:
        good = serve(pki.leaf(ips=("::1",)), Script(implicit=implicit), "::1")
    except OSError:
        pytest.skip("no IPv6 loopback")
    _send(_notifier(good, monkeypatch, "::1"))
    assert good.delivered == 1
    bad = serve(pki.leaf(ips=("::2",)), Script(implicit=implicit), "::1")
    with pytest.raises(ssl.SSLCertVerificationError):
        _send(_notifier(bad, monkeypatch, "::1"))
    _nothing_sensitive(bad)


# --- STARTTLS stripping and injection (held) ----------------------------------------------------


@pytest.mark.parametrize(
    "script",
    [
        Script(offer_starttls=False),
        Script(starttls_reply=b"454 TLS not available\r\n"),
        Script(starttls_reply=b"501 no\r\n"),
        Script(starttls_reply=b"250 ok, carry on in clear\r\n"),
        Script(starttls_reply=b"garbage\r\n"),
    ],
    ids=["not-offered", "454", "501", "250-instead-of-220", "garbage"],
)
def test_stripped_starttls_never_falls_back_to_clear(
    script: Script, python: str, pki: Pki, serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = serve(pki.leaf(("localhost",)), script)
    for _ in range(5):
        with pytest.raises(smtplib.SMTPException):
            _send(_notifier(server, monkeypatch))
    assert server.connections == 5
    _nothing_sensitive(server)


def test_replies_injected_behind_the_220_are_not_believed(
    python: str, pki: Pki, serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = serve(
        pki.leaf(("localhost",)),
        Script(starttls_reply=b"220 go\r\n250-evil\r\n250 AUTH CRAM-MD5\r\n235 ok\r\n"),
    )
    for _ in range(5):
        _send(_notifier(server, monkeypatch))
    assert server.delivered == 5
    assert not [line for line in server.secure if b"CRAM" in line]


# --- the whole-send deadline, phase by phase ----------------------------------------------------


def _timed(notifier: SmtpNotifier) -> tuple[float, BaseException | None]:
    started = time.monotonic()
    try:
        _send(notifier)
    except Exception as exc:
        return time.monotonic() - started, exc
    return time.monotonic() - started, None


@pytest.mark.parametrize(
    "script",
    [
        Script(banner_delay=30),
        Script(ehlo_lines=40, ehlo_line_delay=0.5),
        Script(starttls_delay=30),
        Script(handshake_delay=30),
        Script(implicit=True, handshake_delay=30),
        Script(tls_ehlo_drip=12),
        Script(implicit=True, tls_ehlo_drip=12),
    ],
    ids=[
        "banner",
        "ehlo-drip",
        "starttls-reply",
        "starttls-handshake",
        "implicit-handshake",
        "drip-inside-starttls",
        "drip-inside-implicit-tls",
    ],
)
def test_a_stall_or_drip_in_one_phase_is_cut(
    script: Script, python: str, pki: Pki, serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(smtp_mod, "SMTP_TIMEOUT_S", TIMEOUT)
    server = serve(pki.leaf(("localhost",)), script)
    elapsed, exc = _timed(_notifier(server, monkeypatch))
    assert exc is not None
    assert elapsed < DEADLINE + 1.0, f"held {elapsed:.1f}s against a {DEADLINE}s deadline"
    assert server.delivered == 0


def test_a_deadline_that_fires_during_the_implicit_tls_handshake_still_cuts_the_send(
    python: str, pki: Pki, serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(smtp_mod, "SMTP_TIMEOUT_S", TIMEOUT)
    monkeypatch.setattr(smtp_mod, "SEND_DEADLINE_FACTOR", 0.5)
    server = serve(
        pki.leaf(("localhost",)), Script(implicit=True, handshake_delay=0.8, tls_ehlo_drip=10)
    )
    elapsed, exc = _timed(_notifier(server, monkeypatch))
    assert isinstance(exc, TimeoutError) and elapsed < 2.0, (elapsed, exc)
    assert server.delivered == 0


def test_a_deadline_that_fires_during_the_starttls_handshake_still_cuts_the_send(
    python: str, pki: Pki, serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 1.5 s deadline lands inside a 2 s handshake; then the server drips for 8 s. Every single
    read stays under the 3 s socket timeout. ``p3tls_adv_oldpython_probe.py`` shows the same
    without patching the deadline factor."""
    monkeypatch.setattr(smtp_mod, "SMTP_TIMEOUT_S", 3.0)
    monkeypatch.setattr(smtp_mod, "SEND_DEADLINE_FACTOR", 0.5)
    server = serve(pki.leaf(("localhost",)), Script(handshake_delay=2.0, tls_ehlo_drip=8))
    elapsed, exc = _timed(_notifier(server, monkeypatch))
    assert elapsed < 5.0, (
        f"held {elapsed:.1f}s against a 1.5s deadline; outcome={exc!r}, "
        f"delivered={server.delivered}"
    )


# --- how the outbox files a TLS failure ---------------------------------------------------------


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    eng = make_engine(f"sqlite:///{tmp_path / 'outbox.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng, lazy=True)
    eng.dispose()


def _drain_half_an_hour(
    factory: sessionmaker[Session], notifier: SmtpNotifier, settings: Settings
) -> tuple[list[Outbox], OutboxPause]:
    with factory() as s:
        queue_message(s, [f"p{i}@example.com" for i in range(5)], "[Reno] Hi", "Body")
        s.commit()
    pause, start = OutboxPause(), utcnow()
    for minute in range(31):
        send_outbox(
            factory,
            notifier,
            now=start + timedelta(minutes=minute, seconds=1),
            settings=settings,
            pause=pause,
        )
    with factory() as s:
        return list(s.scalars(select(Outbox))), pause


@MODES
def test_an_expired_server_certificate_is_an_outage_not_a_bad_message(
    implicit: bool,
    python: str,
    pki: Pki,
    serve: Serve,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = serve(pki.leaf(("localhost",), expired=True), Script(implicit=implicit))
    notifier = _notifier(server, monkeypatch)
    settings = Settings(smtp_host="localhost", smtp_port=server.port)
    rows, pause = _drain_half_an_hour(factory, notifier, settings)
    failed = [r for r in rows if r.status == "failed"]
    assert not failed, (
        f"{len(failed)}/{len(rows)} rows failed for good within 30 min, after "
        f"{server.connections} connections, pause strikes={pause.strikes}, "
        f"last_error={failed[0].last_error}"
    )


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P3TLS-3 (Medium): a configuration fault that raises UnicodeError (a doubled dot in "
        "RENO_SMTP_HOST, a non-ASCII password) is filed as a fault of one message, so the whole "
        "queue is failed for good within minutes."
    ),
)
@pytest.mark.parametrize(
    "bad",
    [{"smtp_host": "localhost.."}, {"smtp_password": "pw-" + CANARY + "-é"}],
    ids=["doubled-dot-host", "non-ascii-password"],
)
def test_a_bad_mail_setting_does_not_burn_the_queue(
    bad: dict[str, str],
    pki: Pki,
    serve: Serve,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = serve(pki.leaf(("localhost",)))
    notifier = _notifier(server, monkeypatch, **bad)
    settings = Settings(smtp_host="localhost", smtp_port=server.port)
    rows, pause = _drain_half_an_hour(factory, notifier, settings)
    assert CANARY not in caplog.text and not any(CANARY in (r.last_error or "") for r in rows)
    failed = [r for r in rows if r.status == "failed"]
    assert not failed, f"{len(failed)}/{len(rows)} failed; {failed[0].last_error}"


# --- memory under a hostile server --------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P3TLS-4 (Medium): smtplib keeps every line of a multi-line reply and the send is limited "
        "only in time, so an endless banner (sent in clear, before any certificate is seen) grows "
        "the worker's memory for the whole deadline."
    ),
)
def test_an_endless_banner_does_not_grow_memory_without_limit(
    serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tracemalloc

    monkeypatch.setattr(smtp_mod, "SMTP_TIMEOUT_S", 0.15)  # a 0.6 s deadline, not 120 s
    server = serve(None, Script(flood_banner=True))
    tracemalloc.start()
    try:
        elapsed, exc = _timed(_notifier(server, monkeypatch))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert exc is not None
    assert peak < 20_000_000, (
        f"peak {peak / 1e6:.0f} MB in {elapsed:.1f}s; server pushed {server.flooded / 1e6:.0f} MB"
    )


# --- cutting a TLS socket from another thread ---------------------------------------------------


def test_the_deadline_cut_never_lets_a_write_leave_unencrypted(
    pki: Pki, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire = bytearray()
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(pki.leaf(("localhost",)))
    done = threading.Event()

    def serve_once() -> None:
        conn, _ = srv.accept()
        conn.settimeout(5)
        tls = server_ctx.wrap_socket(conn, server_side=True)
        raw = socket.socket(fileno=os.dup(tls.fileno()))  # sees the bytes on the wire
        raw.settimeout(5)
        try:
            while chunk := raw.recv(4096):
                wire.extend(chunk)
        except OSError:
            pass
        done.set()

    threading.Thread(target=serve_once, daemon=True).start()
    client = ssl.create_default_context().wrap_socket(
        socket.create_connection(("127.0.0.1", srv.getsockname()[1])), server_hostname="localhost"
    )
    in_gap, wrote = threading.Event(), threading.Event()
    real_shutdown = socket.socket.shutdown

    def slow_shutdown(self: socket.socket, how: int) -> None:
        if isinstance(self, ssl.SSLSocket):
            in_gap.set()
            wrote.wait(2)  # the other thread runs here, as it may between any two bytecodes
        real_shutdown(self, how)

    monkeypatch.setattr(socket.socket, "shutdown", slow_shutdown)

    class Holder:
        sock = client

    with smtp_mod._Deadline(Holder(), 0.05):
        in_gap.wait(1)  # a fix that cuts some other way never enters the gap
        with contextlib.suppress(OSError):  # a write after a finished cut just fails
            client.sendall(b"AUTH PLAIN CANARY-7f3a\r\n")
        wrote.set()
        done.wait(3)
    srv.close()
    assert CANARY.encode() not in bytes(wire), "the write left the process in clear text"
