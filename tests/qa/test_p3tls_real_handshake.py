"""QA of e0b06a6 (TLS email on Python 3.11/3.12): REAL TLS handshakes against a local SMTP server.

Certificates are generated per run (test CA, nothing committed). The product code's own
``ssl.create_default_context()`` is left alone: the test CA is trusted through ``SSL_CERT_FILE``.
No network beyond 127.0.0.1. ``old`` runs ``smtplib`` as on Python 3.11/3.12 (``connect`` does not
record the host name), emulated on newer interpreters.
"""

import contextlib
import datetime as dt
import ipaddress
import os
import smtplib
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory, utcnow
from reno_agents.db.models import Outbox
from reno_agents.notify import smtp as smtp_mod
from reno_agents.notify.outbox import OutboxPause, queue_message, send_outbox
from reno_agents.notify.smtp import SmtpNotifier

PASSWORD = "pw-example"


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


# --- certificates --------------------------------------------------------------------------------


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _make_ca(cn: str) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey]:
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name(cn))
        .issuer_name(_name(cn))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=30))
        .not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(True, False, False, False, False, True, True, False, False),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        .sign(key, hashes.SHA256())
    )
    return cert, key


def _make_leaf(
    path: Path,
    ca: tuple[x509.Certificate, ec.EllipticCurvePrivateKey],
    sans: list[x509.GeneralName],
    *,
    expired: bool = False,
) -> Path:
    ca_cert, ca_key = ca
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    end = now - dt.timedelta(days=1) if expired else now + dt.timedelta(days=5)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name("leaf"))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=10))
        .not_valid_after(end)
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False
        )
        .sign(ca_key, hashes.SHA256())
    )
    path.write_bytes(
        cert.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return path


@pytest.fixture(scope="module")
def certs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    d = tmp_path_factory.mktemp("tls")
    ca = _make_ca("qa test ca")
    other = _make_ca("qa untrusted ca")
    both: list[x509.GeneralName] = [
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
    ]
    out = {
        "ca": d / "ca.pem",
        "good": _make_leaf(d / "good.pem", ca, both),
        "wrong_name": _make_leaf(d / "wrong.pem", ca, [x509.DNSName("smtp.example.com")]),
        "dns_only": _make_leaf(d / "dns.pem", ca, [x509.DNSName("localhost")]),
        "expired": _make_leaf(d / "expired.pem", ca, both, expired=True),
        "untrusted": _make_leaf(d / "untrusted.pem", other, both),
    }
    out["ca"].write_bytes(ca[0].public_bytes(serialization.Encoding.PEM))
    return out


@pytest.fixture(autouse=True)
def _trust_test_ca(certs: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(certs["ca"]))


@pytest.fixture(params=["this-python", "old"])
def python(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    if request.param == "old":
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


# --- server --------------------------------------------------------------------------------------


class Server:
    """A small SMTP server with real TLS. ``script`` replaces the whole conversation."""

    def __init__(
        self,
        cert: Path,
        *,
        implicit: bool,
        starttls: str = "ok",  # ok | absent | refused
        script: Callable[["Server", socket.socket], None] | None = None,
    ) -> None:
        self.implicit, self.starttls, self.script = implicit, starttls, script
        self.plain: list[bytes] = []
        self.secure: list[bytes] = []
        self.delivered: list[bytes] = []
        self.sni: list[str | None] = []
        self.connections = 0
        self.stop = threading.Event()
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(str(cert))
        self.ctx.sni_callback = lambda _s, name, _c: self.sni.append(name)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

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
            if self.script is not None:
                self.script(self, conn)
                return
            secure = False
            if self.implicit:
                conn = self.ctx.wrap_socket(conn, server_side=True)
                secure = True
            conn.sendall(b"220 test ESMTP\r\n")
            rd = conn.makefile("rb")
            while line := rd.readline():
                (self.secure if secure else self.plain).append(line.strip())
                cmd = line.strip().upper()
                if cmd.startswith(b"EHLO"):
                    offer = not secure and self.starttls != "absent"
                    conn.sendall(b"250-test\r\n" + (b"250-STARTTLS\r\n" if offer else b""))
                    conn.sendall(b"250 AUTH PLAIN\r\n")
                elif cmd == b"STARTTLS":
                    if self.starttls == "refused":
                        conn.sendall(b"454 TLS not available\r\n")
                        continue
                    conn.sendall(b"220 go ahead\r\n")
                    conn = self.ctx.wrap_socket(conn, server_side=True)
                    rd = conn.makefile("rb")
                    secure = True
                elif cmd.startswith(b"AUTH"):
                    conn.sendall(b"235 ok\r\n")
                elif cmd == b"DATA":
                    conn.sendall(b"354 go\r\n")
                    data = b""
                    while (row := rd.readline()) and row != b".\r\n":
                        data += row
                    self.delivered.append(data)
                    conn.sendall(b"250 queued\r\n")
                elif cmd == b"QUIT":
                    conn.sendall(b"221 bye\r\n")
                    return
                else:
                    conn.sendall(b"250 ok\r\n")
        except (OSError, ValueError):
            return
        finally:
            with contextlib.suppress(OSError):
                conn.close()


@pytest.fixture
def serve(certs: dict[str, Path]) -> Iterator[Callable[..., Server]]:
    made: list[Server] = []

    def make(cert: str = "good", **kw: Any) -> Server:
        made.append(Server(certs[cert], **kw))
        return made[-1]

    yield make
    for s in made:
        s.close()


def _notifier(
    server: Server, monkeypatch: pytest.MonkeyPatch, host: str = "127.0.0.1"
) -> SmtpNotifier:
    if server.implicit:
        monkeypatch.setattr(smtp_mod, "IMPLICIT_TLS_PORT", server.port)
    return SmtpNotifier(
        Settings(smtp_host=host, smtp_port=server.port, smtp_user="reno", smtp_password=PASSWORD)
    )


MODES = pytest.mark.parametrize("implicit", [False, True], ids=["starttls", "implicit"])


# --- a good certificate: the message goes, and only over TLS -------------------------------------


@MODES
@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_real_tls_send_delivers_and_logs_in_only_inside_tls(
    python: str,
    implicit: bool,
    host: str,
    serve: Callable[..., Server],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = serve(implicit=implicit)
    _notifier(server, monkeypatch, host).send(
        ["a@example.com", "b@example.com"], "[Reno] Hi", "Body"
    )
    assert len(server.delivered) == 2
    assert server.connections == 1
    assert server.sni == [None if host == "127.0.0.1" else host]
    assert any(line.startswith(b"AUTH ") for line in server.secure)
    assert all(line.upper().startswith((b"EHLO", b"STARTTLS")) for line in server.plain)


# --- a bad certificate: refused, nothing said ----------------------------------------------------


@MODES
@pytest.mark.parametrize(
    ("cert", "host"),
    [
        ("wrong_name", "127.0.0.1"),
        ("wrong_name", "localhost"),
        ("dns_only", "127.0.0.1"),
        ("expired", "localhost"),
        ("untrusted", "localhost"),
    ],
)
def test_a_bad_certificate_is_refused_before_any_login_or_mail(
    python: str,
    implicit: bool,
    cert: str,
    host: str,
    serve: Callable[..., Server],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = serve(cert, implicit=implicit)
    with pytest.raises(ssl.SSLCertVerificationError):
        _notifier(server, monkeypatch, host).send(["a@example.com"], "s", "b")
    assert server.delivered == [] and server.secure == []
    assert not any(line.upper().startswith((b"AUTH", b"MAIL")) for line in server.plain)


@pytest.mark.parametrize(
    ("mode", "error"),
    [("absent", smtplib.SMTPNotSupportedError), ("refused", smtplib.SMTPResponseException)],
)
def test_no_plaintext_fallback_when_starttls_is_missing_or_refused(
    python: str,
    mode: str,
    error: type[Exception],
    serve: Callable[..., Server],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = serve(implicit=False, starttls=mode)
    with pytest.raises(error):
        _notifier(server, monkeypatch).send(["a@example.com"], "s", "b")
    assert not any(line.upper().startswith((b"AUTH", b"MAIL")) for line in server.plain)
    assert server.delivered == []


# --- the whole-send deadline with TLS ------------------------------------------------------------

TIMEOUT = 1.5
DEADLINE = 4 * TIMEOUT


def _drip_forever(server: Server, conn: socket.socket) -> None:
    end = time.monotonic() + 30
    while not server.stop.is_set() and time.monotonic() < end:
        conn.sendall(b"2")
        time.sleep(0.2)


def _send_in_thread(notifier: SmtpNotifier) -> tuple[threading.Event, list[BaseException]]:
    done, errors = threading.Event(), []

    def run() -> None:
        try:
            notifier.send(["a@example.com"], "s", "b")
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
            errors.append(exc)
        done.set()

    threading.Thread(target=run, daemon=True).start()
    return done, errors


def _assert_cut(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(smtp_mod, "SMTP_TIMEOUT_S", TIMEOUT)
    started = time.monotonic()
    done, errors = _send_in_thread(_notifier(server, monkeypatch))
    finished = done.wait(DEADLINE + 4)
    held = time.monotonic() - started
    server.close()
    assert finished, f"send still blocked after {held:.1f}s; the deadline is {DEADLINE}s"
    assert [type(e) for e in errors] == [TimeoutError], errors


@MODES
def test_a_server_that_drips_after_a_real_handshake_is_cut_at_the_deadline(
    python: str,
    implicit: bool,
    serve: Callable[..., Server],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def script(server: Server, conn: socket.socket) -> None:
        if not implicit:
            conn.sendall(b"220 hi\r\n")
            conn.recv(1024)
            conn.sendall(b"250-test\r\n250 STARTTLS\r\n")
            conn.recv(1024)
            conn.sendall(b"220 go\r\n")
        tls = server.ctx.wrap_socket(conn, server_side=True)
        if not implicit:
            tls.recv(1024)  # the EHLO inside TLS
        _drip_forever(server, tls)

    _assert_cut(serve(implicit=implicit, script=script), monkeypatch)


def test_a_deadline_that_falls_inside_the_implicit_tls_handshake_still_ends_the_send(
    python: str, serve: Callable[..., Server], monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow_lookup(*a: Any, **k: Any) -> Any:
        time.sleep(DEADLINE - 0.4)  # the handshake below then straddles the deadline
        return real(*a, **k)

    def script(server: Server, conn: socket.socket) -> None:
        time.sleep(1.0)  # under the 1.5 s socket timeout
        _drip_forever(server, server.ctx.wrap_socket(conn, server_side=True))

    real = socket.getaddrinfo
    server = serve(implicit=True, script=script)
    monkeypatch.setattr(socket, "getaddrinfo", slow_lookup)
    _assert_cut(server, monkeypatch)


def test_a_deadline_that_falls_inside_the_starttls_handshake_still_ends_the_send(
    python: str, serve: Callable[..., Server], monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG: during ``starttls`` ``smtp.sock`` is still the old, detached socket. ``_Deadline``
    "cuts" that one (a no-op) and its thread exits, so nothing bounds the rest of the send."""

    def script(server: Server, conn: socket.socket) -> None:
        start = time.monotonic()
        conn.sendall(b"220 hi\r\n")
        conn.recv(1024)
        while time.monotonic() - start < DEADLINE - 0.6:  # each line well inside the timeout
            conn.sendall(b"250-x\r\n")
            time.sleep(0.2)
        conn.sendall(b"250 STARTTLS\r\n")
        conn.recv(1024)
        conn.sendall(b"220 go\r\n")
        time.sleep(max(0.0, start + DEADLINE + 0.4 - time.monotonic()))  # about 1 s of stall
        tls = server.ctx.wrap_socket(conn, server_side=True)
        tls.recv(1024)
        _drip_forever(server, tls)

    _assert_cut(serve(implicit=False, script=script), monkeypatch)


# --- a broken handshake --------------------------------------------------------------------------


@MODES
@pytest.mark.parametrize("reply", [b"", b"500 this is not TLS\r\n"], ids=["closes", "garbage"])
def test_a_broken_handshake_is_a_server_error_and_says_nothing_in_the_clear(
    python: str,
    implicit: bool,
    reply: bytes,
    serve: Callable[..., Server],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def script(server: Server, conn: socket.socket) -> None:
        if not implicit:
            conn.sendall(b"220 hi\r\n")
            conn.recv(1024)
            conn.sendall(b"250-test\r\n250 STARTTLS\r\n")
            conn.recv(1024)
            conn.sendall(b"220 go\r\n")
        conn.recv(4096)  # the ClientHello
        conn.sendall(reply)
        conn.shutdown(socket.SHUT_WR)
        while data := conn.recv(4096):
            server.plain.append(data)

    server = serve(implicit=implicit, script=script)
    with pytest.raises(OSError) as caught:
        _notifier(server, monkeypatch).send(["a@example.com"], "s", "b")
    assert not isinstance(caught.value, ValueError)  # the outbox must stop and pause
    assert not any(b"AUTH" in data or b"MAIL" in data for data in server.plain)


# --- the outbox over TLS -------------------------------------------------------------------------


@MODES
def test_the_outbox_marks_a_message_sent_over_real_tls(
    python: str,
    implicit: bool,
    serve: Callable[..., Server],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    server = serve(implicit=implicit)
    notifier = _notifier(server, monkeypatch)
    engine = make_engine(f"sqlite:///{tmp_path / 'o.sqlite3'}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine, lazy=True)
    with factory() as s:
        queue_message(s, ["pm@example.com"], "daily", "body", dedupe_key="d")
        s.commit()
    assert send_outbox(factory, notifier, now=utcnow(), settings=Settings()) == 1
    with factory() as s:
        assert [o.status for o in s.query(Outbox)] == ["sent"]
    engine.dispose()


@pytest.mark.parametrize("cert", ["expired", "wrong_name", "untrusted"])
def test_a_bad_server_certificate_is_a_server_failure_not_a_bad_message(
    cert: str,
    serve: Callable[..., Server],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """BUG: ``ssl.SSLCertVerificationError`` subclasses ``ValueError``, which the outbox reads as
    "this message is bad": no pause, every row tries its own connection, and each row is failed
    for good after ``outbox_max_attempts`` (minutes), not after ``GIVE_UP_AFTER_S`` (a day)."""
    server = serve(cert, implicit=False)
    notifier = _notifier(server, monkeypatch)
    engine = make_engine(f"sqlite:///{tmp_path / 'o.sqlite3'}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine, lazy=True)
    with factory() as s:
        for i in range(3):
            queue_message(s, [f"pm{i}@example.com"], "daily", "body", dedupe_key="d")
        s.commit()
    settings = Settings(outbox_max_attempts=2)
    pause = OutboxPause()
    now = utcnow()
    send_outbox(factory, notifier, now=now, settings=settings, pause=pause)
    first_tick_connections, strikes = server.connections, pause.strikes
    pause.reset()
    send_outbox(factory, notifier, now=now + dt.timedelta(hours=2), settings=settings, pause=pause)
    with factory() as s:
        statuses = sorted(o.status for o in s.query(Outbox))
    engine.dispose()
    assert (first_tick_connections, strikes) == (1, 1), "the batch should stop and pause"
    assert statuses == ["pending"] * 3, "a certificate outage must not fail messages in minutes"
