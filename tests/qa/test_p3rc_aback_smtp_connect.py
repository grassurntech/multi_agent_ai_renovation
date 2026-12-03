"""P3 re-check adversarial QA (backend): the SMTP send deadline during the connect phase."""

import os
import socket as socket_mod
import time

import pytest

from reno_agents.config import Settings
from reno_agents.notify import smtp as smtp_mod
from reno_agents.notify.smtp import SmtpNotifier

TIMEOUT = 0.5
DEADLINE = 4 * TIMEOUT


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(smtp_mod, "SMTP_TIMEOUT_S", TIMEOUT)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P3RC-ABACK-5: the send deadline only starts cutting once ``smtp.sock`` exists. "
        "``socket.create_connection`` tries every address of the name in turn, each for the "
        "full per-socket timeout, and name resolution has no limit at all, so a name with many "
        "unreachable addresses holds the worker for (addresses x 30 s), well past the 120 s "
        "deadline the module docstring promises."
    ),
)
def test_a_name_with_many_unreachable_addresses_is_still_cut_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = socket_mod.getaddrinfo

    def many(host, port, *a, **kw):  # type: ignore[no-untyped-def]
        if host == "mx.rc-blackhole.invalid":
            # 192.0.2.0/24 is TEST-NET-1 (RFC 5737): nothing answers, connects just time out.
            return [
                (socket_mod.AF_INET, socket_mod.SOCK_STREAM, 6, "", (f"192.0.2.{i}", port))
                for i in range(1, 13)
            ]
        return real(host, port, *a, **kw)

    monkeypatch.setattr(socket_mod, "getaddrinfo", many)
    n = SmtpNotifier(
        Settings(smtp_host="mx.rc-blackhole.invalid", smtp_port=25, smtp_starttls=False)
    )
    start = time.monotonic()
    with pytest.raises((TimeoutError, OSError)):
        n.send(["pm@example.com"], "s", "b")
    elapsed = time.monotonic() - start
    assert elapsed < DEADLINE + 1.5, f"held {elapsed:.1f}s against a {DEADLINE}s deadline"
