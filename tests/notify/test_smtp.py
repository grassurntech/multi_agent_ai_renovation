"""SmtpNotifier: one recipient per message, STARTTLS, a 30 s timeout, no secrets in logs."""

import logging
import os
import smtplib
import socket
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from reno_agents.config import Settings
from reno_agents.notify import smtp as smtp_mod
from reno_agents.notify.base import LogNotifier
from reno_agents.notify.smtp import SMTP_TIMEOUT_S, SmtpNotifier

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


class Recorder:
    """A fake ``smtplib.SMTP`` that records the calls made on each connection."""

    connections: list["Recorder"] = []

    def __init__(self, host: str, port: int, timeout: float) -> None:
        self.host, self.port, self.timeout = host, port, timeout
        self.calls: list[str] = []
        self.messages: list[Any] = []
        self.envelopes: list[tuple[Any, Any]] = []
        self.login_args: tuple[str, str] | None = None
        Recorder.connections.append(self)

    def __enter__(self) -> "Recorder":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def quit(self) -> None:
        self.calls.append("quit")

    def close(self) -> None:
        self.calls.append("close")

    def starttls(self, context: Any = None) -> None:
        assert context is not None  # certificate checks on
        self.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.calls.append("login")
        self.login_args = (user, password)

    def send_message(self, msg: Any, from_addr: Any = None, to_addrs: Any = None) -> None:
        self.calls.append("send")
        self.messages.append(msg)
        self.envelopes.append((from_addr, to_addrs))


@pytest.fixture(autouse=True)
def _reset() -> None:
    Recorder.connections = []


def _settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {"smtp_host": "smtp.example.com"}
    return Settings(**(base | kw))


def test_sends_one_message_per_recipient_with_starttls_and_login() -> None:
    settings = _settings(smtp_user="reno", smtp_password="pw-example", smtp_port=2525)
    SmtpNotifier(settings, smtp_class=Recorder).send(
        ["a@example.com", "b@example.com"], "[Reno] Hi", "Line 1\nLine 2"
    )

    [conn] = Recorder.connections
    assert (conn.host, conn.port, conn.timeout) == ("smtp.example.com", 2525, SMTP_TIMEOUT_S)
    assert SMTP_TIMEOUT_S == 30
    assert conn.calls == ["starttls", "login", "send", "send", "quit", "close"]
    assert conn.login_args == ("reno", "pw-example")
    assert [m["To"] for m in conn.messages] == ["a@example.com", "b@example.com"]
    for msg in conn.messages:
        assert msg["From"] == "reno@example.com"
        assert msg["Subject"] == "[Reno] Hi"
        assert msg["Cc"] is None and msg["Bcc"] is None
        assert msg["Message-ID"] and msg["Date"]
        assert msg.get_content() == "Line 1\nLine 2\n"


def test_no_starttls_or_login_when_not_configured() -> None:
    SmtpNotifier(_settings(smtp_starttls=False), smtp_class=Recorder).send(
        ["a@example.com"], "[Reno] Hi", "Body"
    )
    [conn] = Recorder.connections
    assert conn.calls == ["send", "quit", "close"]


def test_connect_error_propagates() -> None:
    class Down:
        def __init__(self, *a: Any, **kw: Any) -> None:
            raise smtplib.SMTPConnectError(421, b"down")

    with pytest.raises(smtplib.SMTPConnectError):
        SmtpNotifier(_settings(), smtp_class=Down).send(["a@example.com"], "[Reno] Hi", "Body")


def test_subject_is_one_line_and_recipient_checked() -> None:
    notifier = SmtpNotifier(_settings(), smtp_class=Recorder)
    notifier.send(["a@example.com"], "[Reno] A\r\nBcc: evil@example.com", "Body")
    [msg] = Recorder.connections[0].messages
    assert msg["Subject"] == "[Reno] A Bcc: evil@example.com" and msg["Bcc"] is None

    with pytest.raises(ValueError):
        notifier.send(["a@example.com\r\nBcc: evil@example.com"], "[Reno] Hi", "Body")
    with pytest.raises(ValueError):
        notifier.send([], "[Reno] Hi", "Body")
    with pytest.raises(TypeError):
        notifier.send("a@example.com", "[Reno] Hi", "Body")


def test_needs_a_host() -> None:
    with pytest.raises(ValueError):
        SmtpNotifier(Settings())


def test_password_stays_out_of_repr_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    notifier = SmtpNotifier(
        _settings(smtp_user="reno", smtp_password="pw-example", smtp_starttls=False),
        smtp_class=Recorder,
    )
    notifier.send(["a@example.com"], "[Reno] Hi", "Body")
    assert "pw-example" not in repr(notifier) and "pw-example" not in caplog.text
    # A password sent without STARTTLS travels in clear: say so once, at start-up.
    assert "STARTTLS" in caplog.text


@pytest.mark.parametrize(
    ("host", "expected"), [("smtp.example.com", SmtpNotifier), ("", LogNotifier)]
)
def test_default_context_picks_the_notifier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, host: str, expected: type
) -> None:
    from reno_agents import config
    from reno_agents.jobs import worker

    monkeypatch.setenv("RENO_SMTP_HOST", host)
    monkeypatch.setenv("RENO_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("RENO_INVENTORY_CSV", str(SAMPLE / "inventory.csv"))
    monkeypatch.setenv("RENO_LABOR_CSV", str(SAMPLE / "labor_rates.csv"))
    monkeypatch.setenv("RENO_TIER_RULES_PATH", str(REPO / "config" / "tier_rules.toml"))
    config.get_settings.cache_clear()
    try:
        ctx = worker.default_context()
    finally:
        config.get_settings.cache_clear()
    assert isinstance(ctx.notifier, expected)
    assert ctx.schedule is True  # the production worker runs the daily schedule


def test_goodbye_failing_after_the_server_accepted_does_not_raise() -> None:
    """A QUIT that times out must not make the outbox send an accepted message again."""

    class QuitFails(Recorder):
        def quit(self) -> None:
            raise TimeoutError("QUIT timed out")

    SmtpNotifier(_settings(), smtp_class=QuitFails).send(["a@example.com"], "[Reno] Hi", "Body")
    [conn] = Recorder.connections
    assert len(conn.messages) == 1 and conn.calls[-1] == "close"


def test_a_failure_before_acceptance_still_raises_and_closes() -> None:
    class SendFails(Recorder):
        def send_message(self, msg: Any, from_addr: Any = None, to_addrs: Any = None) -> None:
            raise smtplib.SMTPDataError(554, b"rejected")

    with pytest.raises(smtplib.SMTPDataError):
        SmtpNotifier(_settings(), smtp_class=SendFails).send(["a@example.com"], "[Reno] Hi", "B")
    assert Recorder.connections[0].calls[-1] == "close"


def test_port_465_uses_implicit_tls(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []

    class Ssl(Recorder):
        # Created unconnected and connected inside the send's deadline (see _Deadline).
        def __init__(self, timeout: float, context: Any) -> None:
            super().__init__("", 0, timeout)
            seen.append({"context": context})

        def connect(self, host: str, port: int) -> None:
            self.host, self.port = host, port
            self.calls.append("connect")

    monkeypatch.setattr(smtplib, "SMTP_SSL", Ssl)
    SmtpNotifier(_settings(smtp_port=465)).send(["a@example.com"], "[Reno] Hi", "Body")
    [conn] = Recorder.connections
    assert seen and seen[0]["context"] is not None
    assert "starttls" not in conn.calls and conn.calls[:2] == ["connect", "send"]
    assert (conn.host, conn.port) == ("smtp.example.com", 465)


def test_user_without_password_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    SmtpNotifier(_settings(smtp_user="reno"), smtp_class=Recorder)
    assert "SMTP login is skipped" in caplog.text


# --- the deadline covers the whole send (M8 follow-up) -----------------------------------------


def _slow_server(script: Any) -> tuple[int, Any]:
    """A local server that runs ``script(conn)`` for its one connection."""
    import socket
    import threading

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def serve() -> None:
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        with conn:
            try:
                script(conn)
            except OSError:
                return

    threading.Thread(target=serve, daemon=True).start()
    return srv.getsockname()[1], srv


def test_a_server_that_drips_its_goodbye_cannot_hold_the_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import time

    from reno_agents.notify import smtp as smtp_mod

    def script(conn: Any) -> None:
        f = conn.makefile("rwb")
        f.write(b"220 hi\r\n")
        f.flush()
        while True:
            line = f.readline()
            if not line:
                return
            cmd = line[:4].upper()
            if cmd in (b"EHLO", b"HELO") or cmd in (b"MAIL", b"RCPT"):
                f.write(b"250 ok\r\n")
            elif cmd == b"DATA":
                f.write(b"354 go\r\n")
                f.flush()
                while f.readline().rstrip() != b".":
                    pass
                f.write(b"250 queued\r\n")
            elif cmd == b"QUIT":
                f.flush()
                for _ in range(200):  # one byte at a time, never finishing the line
                    conn.sendall(b"2")
                    time.sleep(0.1)
                return
            f.flush()

    port, srv = _slow_server(script)
    monkeypatch.setattr(smtp_mod, "SMTP_TIMEOUT_S", 0.5)
    notifier = SmtpNotifier(_settings(smtp_host="127.0.0.1", smtp_port=port, smtp_starttls=False))
    done = threading.Event()

    def send() -> None:
        notifier.send(["a@example.com"], "[Reno] Hi", "Body")  # the message was accepted: no error
        done.set()

    threading.Thread(target=send, daemon=True).start()
    assert done.wait(5.0)  # four timeouts of 0.5 s at most, not the 20 s of dripping
    srv.close()


def test_a_slow_name_lookup_does_not_defeat_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from reno_agents.notify import smtp as smtp_mod

    def script(conn: Any) -> None:
        for _ in range(200):  # a banner that never ends
            conn.sendall(b"2")
            time.sleep(0.1)

    port, srv = _slow_server(script)
    real = socket_getaddrinfo = __import__("socket").getaddrinfo

    def slow(*a: Any, **k: Any) -> Any:
        time.sleep(1.2)  # longer than the 1 s deadline
        return real(*a, **k)

    monkeypatch.setattr("socket.getaddrinfo", slow)
    monkeypatch.setattr(smtp_mod, "SMTP_TIMEOUT_S", 0.25)
    notifier = SmtpNotifier(_settings(smtp_host="127.0.0.1", smtp_port=port, smtp_starttls=False))
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        notifier.send(["a@example.com"], "[Reno] Hi", "Body")
    assert time.monotonic() - started < 4.0
    srv.close()
    assert socket_getaddrinfo is real


# --- TLS on a connection that is connected inside the deadline ----------------------------------


@pytest.fixture
def old_smtplib(monkeypatch: pytest.MonkeyPatch) -> None:
    """``smtplib`` as on Python 3.11 and 3.12, whatever runs the tests: only the constructor
    records the host name, though TLS reads it from there; a later ``connect`` does not."""
    connect = smtplib.SMTP.connect
    ssl_socket = smtplib.SMTP_SSL._get_socket

    def old_connect(self: Any, host: str = "localhost", port: int = 0, *args: Any) -> Any:
        self._built_with = getattr(self, "_host", "")
        try:
            return connect(self, host, port, *args)
        finally:
            self._host = self._built_with

    def old_ssl_socket(self: Any, host: str, port: int, timeout: float) -> Any:
        self._host = self._built_with
        return ssl_socket(self, host, port, timeout)

    monkeypatch.setattr(smtplib.SMTP, "connect", old_connect)
    monkeypatch.setattr(smtplib.SMTP_SSL, "_get_socket", old_ssl_socket)


class _Handshake(Exception):
    """Raised in place of a TLS handshake, once the name to check has been seen."""


class _NameRecorder:
    """Stands in for the TLS context: records the name the certificate would be checked against."""

    def __init__(self) -> None:
        self.names: list[str | None] = []

    def wrap_socket(self, sock: Any, server_hostname: str | None = None) -> Any:
        self.names.append(server_hostname)
        raise _Handshake


def _offers_starttls(conn: Any) -> None:
    f = conn.makefile("rwb")
    f.write(b"220 hi\r\n")
    f.flush()
    while line := f.readline():
        if line[:4].upper() == b"EHLO":
            f.write(b"250-test\r\n250 STARTTLS\r\n")
        else:
            f.write(b"220 go ahead\r\n")
        f.flush()


@pytest.mark.parametrize("implicit", [False, True], ids=["starttls", "implicit-tls"])
@pytest.mark.parametrize("python", ["this-python", "python-3.12"])
def test_tls_checks_the_certificate_against_the_configured_host(
    implicit: bool, python: str, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reno_agents.notify import smtp as smtp_mod

    if python == "python-3.12":
        request.getfixturevalue("old_smtplib")
    port, srv = _slow_server(_offers_starttls)
    context = _NameRecorder()
    monkeypatch.setattr(smtp_mod.ssl, "create_default_context", lambda: context)
    if implicit:
        monkeypatch.setattr(smtp_mod, "IMPLICIT_TLS_PORT", port)
    notifier = SmtpNotifier(_settings(smtp_host="127.0.0.1", smtp_port=port))

    with pytest.raises(_Handshake):
        notifier.send(["a@example.com"], "[Reno] Hi", "Body")
    assert context.names == ["127.0.0.1"]
    srv.close()


class _KernelOnlySocket(socket.socket):
    """Records how the deadline cuts a connection."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []

    def shutdown(self, how: int) -> None:  # what ``SSLSocket`` overrides to drop its TLS state
        self.calls.append("shutdown")

    def close(self) -> None:
        self.calls.append("close")


def test_the_deadline_cuts_below_the_tls_layer_and_leaves_closing_to_the_sender() -> None:
    """``SSLSocket.shutdown``/``close`` forget the TLS state first, so a send running in the other
    thread could go out unencrypted. The deadline must only shut the connection down."""
    smtp = SimpleNamespace(sock=_KernelOnlySocket())
    with smtp_mod._Deadline(smtp, 0.01) as deadline:
        assert deadline.fired.wait(2)
        time.sleep(0.2)
    assert smtp.sock.calls == []
    socket.socket.close(smtp.sock)


def test_the_deadline_cuts_a_socket_that_replaces_the_first_one() -> None:
    """STARTTLS swaps ``smtp.sock``: cutting once is not enough."""
    old, mine, theirs = socket.socket(), *socket.socketpair()
    smtp = SimpleNamespace(sock=old)
    with smtp_mod._Deadline(smtp, 0.01) as deadline:
        assert deadline.fired.wait(2)
        time.sleep(0.2)
        smtp.sock = mine
        theirs.settimeout(2)
        assert theirs.recv(1) == b""  # the new connection was shut down too
    for sock in (old, mine, theirs):
        sock.close()


@pytest.mark.parametrize("implicit", [False, True], ids=["starttls", "implicit-tls"])
def test_a_handshake_that_drips_ends_within_the_socket_timeout(
    implicit: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deadline cannot reach the socket during STARTTLS; the handshake's own limit must."""

    def script(conn: Any) -> None:
        if not implicit:
            conn.sendall(b"220 hi\r\n")
            conn.recv(1024)
            conn.sendall(b"250-test\r\n250 STARTTLS\r\n")
            conn.recv(1024)
            conn.sendall(b"220 go\r\n")
        conn.recv(4096)  # the ClientHello
        conn.sendall(b"\x16\x03\x03\x40\x00")  # a 16 kB handshake record, one byte at a time
        for _ in range(100):
            time.sleep(0.1)
            conn.sendall(b"\x00")

    port, srv = _slow_server(script)
    monkeypatch.setattr(smtp_mod, "SMTP_TIMEOUT_S", 1.0)
    if implicit:
        monkeypatch.setattr(smtp_mod, "IMPLICIT_TLS_PORT", port)
    notifier = SmtpNotifier(_settings(smtp_host="127.0.0.1", smtp_port=port))
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        notifier.send(["a@example.com"], "s", "b")
    assert time.monotonic() - started < 3.0  # one timeout, well inside the 4 s deadline
    srv.close()
