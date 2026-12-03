"""``SmtpNotifier``: the ``Notifier`` that sends real email over SMTP (stdlib ``smtplib``).

Every recipient gets a message of their own (``To:`` names only them), so no one sees who else
was told (TD-016). The worker reaches it only through the outbox (``notify.outbox``), which passes
one recipient per call; a call with several opens one connection and sends one message each.

The connection uses ``settings.smtp_host``/``smtp_port`` with a 30 s timeout per socket
operation and a deadline of four times that for the whole send (a server that drips one byte at a
time cannot hold the worker: the socket is cut and ``TimeoutError`` raised), upgrades with
STARTTLS (certificate checked) when ``smtp_starttls`` is on (port 465 uses implicit TLS instead),
and logs in when ``smtp_user`` and ``smtp_password`` are set. Once the server has accepted the
messages, a failure while closing the connection is ignored: it must not make the outbox send
them again. The password lives in a ``SecretStr`` and is never logged or shown in
``repr``. Failures propagate: the outbox decides whether to retry.
"""

from __future__ import annotations

import contextlib
import logging
import smtplib
import socket
import ssl
import threading
from collections.abc import Callable, Sequence
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid, parseaddr
from typing import Any

from reno_agents.config import Settings
from reno_agents.notify.outbox import NO_SUBJECT, check_address, one_line

log = logging.getLogger(__name__)

SMTP_TIMEOUT_S = 30  # per socket operation
SEND_DEADLINE_FACTOR = 4  # one whole send (connect to quit) may take this many timeouts, no more
IMPLICIT_TLS_PORT = 465


def _close(smtp: Any) -> None:
    with contextlib.suppress(Exception):
        smtp.close()


class _Deadline:
    """Cuts the connection when one whole send has run too long.

    ``timeout`` on a socket limits each read, so a server that sends one byte now and then can
    keep a send alive for ever. This timer shuts the socket down from another thread, which makes
    the blocked read fail at once, whatever the server is doing.
    """

    def __init__(self, smtp: Any, seconds: float) -> None:
        self.fired = threading.Event()
        self._done = threading.Event()
        self._smtp = smtp
        self._seconds = seconds
        self._thread = threading.Thread(target=self._watch, daemon=True)

    def __enter__(self) -> _Deadline:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._done.set()

    def _watch(self) -> None:
        if self._done.wait(self._seconds):
            return  # finished in time
        self.fired.set()
        # Keep cutting until the send ends. There is no socket while the name is being resolved,
        # and STARTTLS replaces it: during that handshake ``smtp.sock`` is a detached shell (the
        # handshake itself ends within the socket timeout), and the new socket is cut next.
        while not self._done.is_set():
            sock = getattr(self._smtp, "sock", None)
            if sock is not None:
                # Shut down below any TLS layer and leave closing to the sender:
                # ``SSLSocket.shutdown``/``close`` forget the TLS state first, and a write from
                # the sending thread at that moment would go out unencrypted.
                with contextlib.suppress(Exception):
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)
            self._done.wait(0.05)


class SmtpNotifier:
    """Sends each message to one recipient over SMTP. ``smtp_class`` is replaceable for tests."""

    def __init__(self, settings: Settings, *, smtp_class: Callable[..., Any] | None = None) -> None:
        if not settings.smtp_host:
            raise ValueError("SmtpNotifier needs RENO_SMTP_HOST")
        self._host = settings.smtp_host
        self._port = settings.smtp_port
        self._user = settings.smtp_user
        self._password = settings.smtp_password
        self._from = settings.smtp_from
        self._starttls = settings.smtp_starttls
        self._smtp_class = smtp_class
        self._from_address = parseaddr(self._from)[1]
        domain = self._from_address.rpartition("@")[2]
        self._msgid_domain = domain or "localhost"
        if self._user and not self._password:
            log.warning("RENO_SMTP_USER is set without RENO_SMTP_PASSWORD: SMTP login is skipped")
        if (
            self._user
            and self._password
            and not (self._starttls or self._port == IMPLICIT_TLS_PORT)
        ):
            log.warning("SMTP login without STARTTLS: the password is sent unencrypted")

    def __repr__(self) -> str:
        return f"SmtpNotifier(host={self._host!r}, port={self._port}, starttls={self._starttls})"

    def send(self, to: Sequence[str], subject: str, body: str) -> None:
        if isinstance(to, str):
            raise TypeError("to must be a sequence of addresses, not a single string")
        messages = [self._message(check_address(addr), subject, body) for addr in to]
        if not messages:
            raise ValueError("no recipient")
        smtp = self._new()
        with _Deadline(smtp, SEND_DEADLINE_FACTOR * SMTP_TIMEOUT_S) as deadline:
            try:
                if self._smtp_class is None:
                    smtp.connect(self._host, self._port)  # inside the deadline: banner included
                    if deadline.fired.is_set():
                        raise TimeoutError("past the time limit")  # a slow name lookup used it up
                if self._starttls and self._port != IMPLICIT_TLS_PORT:
                    smtp.starttls(context=ssl.create_default_context())
                    if deadline.fired.is_set():
                        raise TimeoutError("past the time limit")  # during the handshake
                if self._user and self._password:
                    smtp.login(self._user, self._password.get_secret_value())
                for msg in messages:
                    # The envelope is the validated address itself, never what the mail library
                    # would read back out of the header.
                    smtp.send_message(msg, from_addr=self._from_address, to_addrs=[msg["To"]])
            except BaseException as exc:
                _close(smtp)
                if deadline.fired.is_set() and isinstance(exc, Exception):
                    raise TimeoutError("the SMTP send ran past its time limit") from None
                raise
            # Still inside the deadline: a server that drips its goodbye must not hold the send.
            # Accepted already, so a bad goodbye is ignored (it must not make the outbox re-send).
            with contextlib.suppress(Exception):
                smtp.quit()
            _close(smtp)

    def _new(self) -> Any:
        """A connection object. Real ones are created unconnected, so ``send`` can connect inside
        its deadline; a test's ``smtp_class`` connects as it is built."""
        if self._smtp_class is not None:
            return self._smtp_class(self._host, self._port, timeout=SMTP_TIMEOUT_S)
        smtp: Any
        if self._port == IMPLICIT_TLS_PORT:
            smtp = smtplib.SMTP_SSL(timeout=SMTP_TIMEOUT_S, context=ssl.create_default_context())
        else:
            smtp = smtplib.SMTP(timeout=SMTP_TIMEOUT_S)
        # TLS checks the certificate against ``_host``. Python 3.11 and 3.12 set it only in the
        # constructor, not in ``connect``, so without this every TLS handshake is refused there.
        smtp._host = self._host
        return smtp

    def _message(self, to: str, subject: str, body: str) -> EmailMessage:
        msg = EmailMessage()
        msg["From"] = self._from
        msg["To"] = to
        if [a for _, a in getaddresses(msg.get_all("To", []))] != [to]:
            raise ValueError("invalid recipient address")  # the header must read back as one `to`
        msg["Subject"] = one_line(subject) or NO_SUBJECT
        msg["Date"] = formatdate(usegmt=True)
        msg["Message-ID"] = make_msgid(domain=self._msgid_domain)
        msg.set_content(body)
        return msg
