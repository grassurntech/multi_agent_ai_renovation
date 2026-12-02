"""SmtpNotifier: one recipient per message, STARTTLS, a 30 s timeout, no secrets in logs."""

import logging
import os
import smtplib
from pathlib import Path
from typing import Any

import pytest

from reno_agents.config import Settings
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
