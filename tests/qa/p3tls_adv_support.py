"""Throw-away certificates and a hostile SMTP server on 127.0.0.1 for the mail TLS attacks.

Keys are generated into a temporary directory at test time; nothing here is committed key
material. Uses only the standard library and ``cryptography`` for the certificates, so the server
half also runs on an older interpreter.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import ipaddress
import socket
import ssl
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Pki:
    """One private CA; ``leaf`` returns a PEM file holding a server certificate and its key."""

    root: Path
    ca_file: Path = field(init=False)

    def __post_init__(self) -> None:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        self._x509, self._hashes, self._ser, self._ec = x509, hashes, serialization, ec
        self._key = ec.generate_private_key(ec.SECP256R1())
        self._name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "QA throwaway CA")])
        now = dt.datetime.now(dt.timezone.utc)  # noqa: UP017 - also runs on 3.10
        ski = x509.SubjectKeyIdentifier.from_public_key(self._key.public_key())
        self._ca = (
            x509.CertificateBuilder()
            .subject_name(self._name)
            .issuer_name(self._name)
            .public_key(self._key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=30))
            .not_valid_after(now + dt.timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    key_cert_sign=True,
                    crl_sign=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(ski, critical=False)
            .sign(self._key, hashes.SHA256())
        )
        self.ca_file = self.root / "ca.pem"
        self.ca_file.write_bytes(self._ca.public_bytes(serialization.Encoding.PEM))
        self._n = 0

    def leaf(
        self,
        dns: tuple[str, ...] = (),
        ips: tuple[str, ...] = (),
        *,
        cn: str = "qa-leaf",
        expired: bool = False,
        authority_key_id: bool = True,
    ) -> Path:
        x509, ser = self._x509, self._ser
        key = self._ec.generate_private_key(self._ec.SECP256R1())
        now = dt.datetime.now(dt.timezone.utc)  # noqa: UP017 - also runs on 3.10
        end = now - dt.timedelta(days=1) if expired else now + dt.timedelta(days=10)
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, cn)]))
            .issuer_name(self._name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=10))
            .not_valid_after(end)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
            )
        )
        if authority_key_id:
            builder = builder.add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(self._key.public_key()),
                critical=False,
            )
        names: list[Any] = [x509.DNSName(n) for n in dns]
        names += [x509.IPAddress(ipaddress.ip_address(i)) for i in ips]
        if names:
            builder = builder.add_extension(x509.SubjectAlternativeName(names), critical=False)
        cert = builder.sign(self._key, self._hashes.SHA256())
        self._n += 1
        path = self.root / f"leaf{self._n}.pem"
        path.write_bytes(
            cert.public_bytes(ser.Encoding.PEM)
            + key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())
        )
        return path


@dataclass
class Script:
    """How the server misbehaves. Every delay is in seconds."""

    implicit: bool = False
    offer_starttls: bool = True
    starttls_reply: bytes = b"220 go ahead\r\n"
    banner_delay: float = 0.0
    ehlo_lines: int = 0  # extra continuation lines in the first EHLO reply
    ehlo_line_delay: float = 0.0
    starttls_delay: float = 0.0
    handshake_delay: float = 0.0
    tls_ehlo_drip: float = 0.0  # keep the EHLO reply inside TLS going for this long
    drip_every: float = 0.5
    flood_banner: bool = False  # an endless multi-line banner, as fast as the wire takes it


class MailServer:
    """Serves any number of connections on 127.0.0.1 (or ::1) and records what it was sent."""

    def __init__(self, cert: Path | None, script: Script | None = None, host: str = "127.0.0.1"):
        self.script = script or Script()
        self.ctx: ssl.SSLContext | None = None
        if cert is not None:
            self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.ctx.load_cert_chain(cert)
        self.clear: list[bytes] = []  # command lines received without TLS
        self.secure: list[bytes] = []  # command lines received inside TLS
        self.sni: list[str | None] = []
        self.connections = 0
        self.delivered = 0
        self.flooded = 0
        if self.ctx is not None:
            self.ctx.sni_callback = lambda _s, name, _c: self.sni.append(name)
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        self._srv = socket.socket(family)
        self._srv.bind((host, 0))
        self._srv.listen(20)
        self.port = self._srv.getsockname()[1]
        self._stop = threading.Event()
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        self._stop.set()
        self._srv.close()

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        live = conn
        try:
            conn.settimeout(20)
            sc = self.script
            if sc.implicit:
                time.sleep(sc.handshake_delay)
                assert self.ctx is not None
                live = self.ctx.wrap_socket(conn, server_side=True)
                self._talk(live, secure=True, greet=True)
                return
            if sc.flood_banner:
                chunk = (b"220-" + b"A" * 1000 + b"\r\n") * 200
                while not self._stop.is_set():
                    conn.sendall(chunk)
                    self.flooded += len(chunk)
                return
            if not self._talk(conn, secure=False, greet=True):
                return
            time.sleep(sc.handshake_delay)
            assert self.ctx is not None
            live = self.ctx.wrap_socket(conn, server_side=True)
            self._talk(live, secure=True, greet=False)
        except (OSError, ValueError):
            return
        finally:
            with contextlib.suppress(OSError):
                live.close()

    def _talk(self, conn: socket.socket, *, secure: bool, greet: bool) -> bool:
        """Speak SMTP. Returns True when the client asked for STARTTLS and was told to go on."""
        sc = self.script
        log = self.secure if secure else self.clear
        reader = conn.makefile("rb")
        if greet:
            time.sleep(sc.banner_delay)
            conn.sendall(b"220 qa.example.com ready\r\n")
        while line := reader.readline():
            log.append(line.rstrip(b"\r\n"))
            verb = line[:4].upper()
            if verb == b"EHLO":
                if secure and sc.tls_ehlo_drip:
                    end = time.monotonic() + sc.tls_ehlo_drip
                    while time.monotonic() < end and not self._stop.is_set():
                        conn.sendall(b"250-still-here\r\n")
                        time.sleep(sc.drip_every)
                if not secure:
                    for _ in range(sc.ehlo_lines):
                        time.sleep(sc.ehlo_line_delay)
                        conn.sendall(b"250-padding\r\n")
                    if sc.ehlo_lines:
                        time.sleep(sc.ehlo_line_delay)
                reply = b"250-qa.example.com\r\n"
                if not secure and sc.offer_starttls:
                    reply += b"250-STARTTLS\r\n"
                conn.sendall(reply + b"250 AUTH PLAIN LOGIN\r\n")
            elif verb == b"STAR":
                time.sleep(sc.starttls_delay)
                conn.sendall(sc.starttls_reply)
                return sc.starttls_reply.startswith(b"220")
            elif verb == b"AUTH":
                conn.sendall(b"235 ok\r\n")
            elif verb == b"DATA":
                conn.sendall(b"354 go\r\n")
                while (body := reader.readline()) and body.rstrip() != b".":
                    log.append(body.rstrip(b"\r\n"))
                self.delivered += 1
                conn.sendall(b"250 queued\r\n")
            elif verb == b"QUIT":
                conn.sendall(b"221 bye\r\n")
                return False
            else:
                conn.sendall(b"250 ok\r\n")
        return False
