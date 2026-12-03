# ruff: noqa: E501, B023, SIM105, B007  (written by the re-check QA agents; long scenario lines)
"""P3 re-check adversarial QA (backend): what actually goes over the wire to a real local socket
server: SMTP smuggling through the body, header injection through the subject, long addresses,
and the legacy-row paths into the outbox."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker
from test_p3rc_aback_smtp_server import StallServer

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory, utcnow
from reno_agents.db.models import Outbox
from reno_agents.notify.outbox import send_outbox
from reno_agents.notify.smtp import SmtpNotifier


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def server() -> Iterator[StallServer]:
    srv = StallServer("ok")
    yield srv
    srv.close()


def _notifier(srv: StallServer) -> SmtpNotifier:
    return SmtpNotifier(Settings(smtp_host="127.0.0.1", smtp_port=srv.port, smtp_starttls=False))


SMUGGLE = [
    "hello\r\n.\r\nMAIL FROM:<evil@evil.example>\r\nRCPT TO:<evil@evil.example>\r\nDATA\r\nx\r\n.\r\n",
    "hello\n.\nMAIL FROM:<evil@evil.example>\nRCPT TO:<evil@evil.example>\nDATA\nx\n.\n",
    "hello\r.\rMAIL FROM:<evil@evil.example>\rRCPT TO:<evil@evil.example>\rDATA\rx\r.\r",
    "hello\n.\r\nRCPT TO:<evil@evil.example>\r\n",
    "hello\r\n.\nRCPT TO:<evil@evil.example>\r\n",
    ".\r\nQUIT\r\n",
    "a . RCPT TO:<evil@evil.example>",
]


@pytest.mark.parametrize("body", SMUGGLE)
def test_a_body_cannot_end_the_message_and_start_another(server: StallServer, body: str) -> None:
    _notifier(server).send(["pm@example.com"], "daily", body)
    assert len(server.delivered) == 1, server.delivered
    assert all("evil.example" not in r for r in server.delivered[0][1])


@pytest.mark.parametrize(
    "subject",
    [
        "hi\r\nBcc: evil@evil.example",
        "hi\nBcc: evil@evil.example",
        "hi Bcc: evil@evil.example",
        "hi\x85Bcc: evil@evil.example",
        "=?utf-8?q?hi=0D=0ABcc=3A_evil=40evil.example?=",
    ],
)
def test_a_subject_cannot_add_a_header(server: StallServer, subject: str) -> None:
    _notifier(server).send(["pm@example.com"], subject, "body")
    raw = server.delivered[0][2].split(b"\r\n\r\n", 1)[0].lower()
    assert b"\r\nbcc:" not in raw
    assert all("evil.example" not in r for r in server.delivered[0][1])


def test_the_longest_allowed_address_reaches_the_envelope_unfolded(server: StallServer) -> None:
    local = "a" * 64
    domain = ".".join(["b" * 60, "c" * 60, "d" * 60]) + ".com"  # 254 characters in all
    addr = f"{local}@{domain}"[:254].rstrip(".-")
    assert len(addr) <= 254
    _notifier(server).send([addr], "s", "b")
    assert server.delivered[0][1][0].endswith(f"<{addr}>")


# --- rows already in the database ----------------------------------------------------------------


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    eng = make_engine(f"sqlite:///{tmp_path / 'wire.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng, lazy=True)
    eng.dispose()


LEGACY = [
    "=?utf-8?q?a=40evil.example=2C?=pm@example.com",  # encoded word
    "evil.example:pm@example.com",  # group syntax
    "pm@example.com,evil@evil.example",  # a list
    "pm@example.com evil@evil.example",
    "pm@exämple.com",
    "pm@example.c",
    "a@b",
    "рm@example.com",  # Cyrillic p
]


def test_old_outbox_rows_with_odd_addresses_never_reach_the_server_or_block_good_ones(
    server: StallServer, factory: sessionmaker[Session]
) -> None:
    with factory() as s:
        for i, bad in enumerate(LEGACY):
            s.add(Outbox(to=[bad], subject=f"old {i}", body="b"))
        s.add(Outbox(to=["good@example.com"], subject="good", body="b"))
        s.commit()
    settings = Settings(smtp_host="127.0.0.1", smtp_port=server.port, smtp_starttls=False)
    sent = send_outbox(factory, _notifier(server), now=utcnow(), settings=settings, limit=50)
    assert sent == 1
    assert [r[1] for r in server.delivered] == [["rcpt to:<good@example.com>"]] or all(
        "good@example.com" in r[1][0] for r in server.delivered
    )
    assert len(server.delivered) == 1
    with factory() as s:
        rows = {o.subject: o for o in s.query(Outbox)}
    assert rows["good"].status == "sent"
    assert all(rows[f"old {i}"].status == "pending" for i in range(len(LEGACY)))  # retried later
    assert all(rows[f"old {i}"].attempts == 1 for i in range(len(LEGACY)))
