"""``SmtpNotifier``: the ``Notifier`` that sends real email over SMTP (stdlib ``smtplib``).

Every recipient gets a message of their own (``To:`` names only them), so no one sees who else
was told (TD-016). The worker reaches it only through the outbox (``notify.outbox``), which passes
one recipient per call; a call with several opens one connection and sends one message each.

The connection uses ``settings.smtp_host``/``smtp_port`` with a 30 s timeout, upgrades with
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
import ssl
from collections.abc import Callable, Sequence
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from typing import Any

from reno_agents.config import Settings
from reno_agents.notify.outbox import NO_SUBJECT, check_address, one_line

log = logging.getLogger(__name__)

SMTP_TIMEOUT_S = 30
IMPLICIT_TLS_PORT = 465


def _close(smtp: Any) -> None:
    with contextlib.suppress(Exception):
        smtp.close()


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
        domain = parseaddr(self._from)[1].rpartition("@")[2]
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
        smtp = self._connect()
        try:
            if self._starttls and self._port != IMPLICIT_TLS_PORT:
                smtp.starttls(context=ssl.create_default_context())
            if self._user and self._password:
                smtp.login(self._user, self._password.get_secret_value())
            for msg in messages:
                smtp.send_message(msg)
        except BaseException:
            _close(smtp)
            raise
        with contextlib.suppress(Exception):  # accepted already: a bad goodbye must not re-send
            smtp.quit()
        _close(smtp)

    def _connect(self) -> Any:
        if self._smtp_class is not None:
            return self._smtp_class(self._host, self._port, timeout=SMTP_TIMEOUT_S)
        if self._port == IMPLICIT_TLS_PORT:
            return smtplib.SMTP_SSL(
                self._host,
                self._port,
                timeout=SMTP_TIMEOUT_S,
                context=ssl.create_default_context(),
            )
        return smtplib.SMTP(self._host, self._port, timeout=SMTP_TIMEOUT_S)

    def _message(self, to: str, subject: str, body: str) -> EmailMessage:
        msg = EmailMessage()
        msg["From"] = self._from
        msg["To"] = to
        msg["Subject"] = one_line(subject) or NO_SUBJECT
        msg["Date"] = formatdate(usegmt=True)
        msg["Message-ID"] = make_msgid(domain=self._msgid_domain)
        msg.set_content(body)
        return msg
