"""Run ``notify/smtp.py`` against real TLS on whatever interpreter runs this script, including
one older than the project supports (3.10 shares ``smtplib``'s host-name handling with 3.11 and
3.12, so it needs no simulation).

    uv run python tests/qa/p3tls_adv_oldpython_probe.py certs DIR     # needs ``cryptography``
    PYTHON tests/qa/p3tls_adv_oldpython_probe.py run DIR SMTP_PY      # standard library only

``SMTP_PY`` is any copy of ``smtp.py`` (for example the base commit's, written with ``git
show``). Its three ``reno_agents`` imports are replaced by stubs.
"""

from __future__ import annotations

import importlib.util
import os
import platform
import sys
import time
import types
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from p3tls_adv_support import MailServer, Pki, Script  # noqa: E402

CERTS: dict[str, dict[str, Any]] = {
    "good": {"dns": ("localhost",)},
    "other-name": {"dns": ("mail.example.com",)},
    "expired": {"dns": ("localhost",), "expired": True},
    "cn-only": {"cn": "localhost"},
    "no-authority-key-id": {"dns": ("localhost",), "authority_key_id": False},
}


def make_certs(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    pki = Pki(out)
    for name, kw in CERTS.items():
        pki.leaf(**kw).rename(out / f"{name}.pem")


def load(smtp_py: Path) -> Any:
    config = types.ModuleType("reno_agents.config")
    config.Settings = object  # type: ignore[attr-defined]
    outbox = types.ModuleType("reno_agents.notify.outbox")
    outbox.NO_SUBJECT = "(no subject)"  # type: ignore[attr-defined]
    outbox.check_address = str.strip  # type: ignore[attr-defined]
    outbox.one_line = str  # type: ignore[attr-defined]
    for name in ("reno_agents", "reno_agents.notify"):
        sys.modules[name] = types.ModuleType(name)
    sys.modules[config.__name__] = config
    sys.modules[outbox.__name__] = outbox
    spec = importlib.util.spec_from_file_location("smtp_under_test", smtp_py)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def attempt(mod: Any, certs: Path, cert: str, script: Script, host: str = "localhost") -> str:
    server = MailServer(certs / f"{cert}.pem", script)
    mod.IMPLICIT_TLS_PORT = server.port if script.implicit else 465
    settings = types.SimpleNamespace(
        smtp_host=host,
        smtp_port=server.port,
        smtp_user=None,
        smtp_password=None,
        smtp_from="reno@example.com",
        smtp_starttls=True,
    )
    started = time.monotonic()
    try:
        mod.SmtpNotifier(settings).send(["pm@example.com"], "Hi", "Body")
        result = "sent"
    except Exception as exc:
        result = f"{type(exc).__name__}: {str(exc)[:90]}"
    elapsed = time.monotonic() - started
    server.close()
    return f"{elapsed:5.1f}s delivered={server.delivered} {result}"


def run(certs: Path, smtp_py: Path) -> None:
    os.environ["SSL_CERT_FILE"] = str(certs / "ca.pem")
    mod = load(smtp_py)
    print(f"Python {platform.python_version()}  {smtp_py.name}")
    for implicit in (False, True):
        mode = "implicit" if implicit else "starttls"
        for cert in CERTS:
            print(
                f"  {mode:8} cert={cert:20} {attempt(mod, certs, cert, Script(implicit=implicit))}"
            )
        dotted = attempt(mod, certs, "good", Script(implicit=implicit), "localhost.")
        print(f"  {mode:8} host='localhost.' good cert   {dotted}")
    mod.SMTP_TIMEOUT_S = 1.0
    late = Script(
        banner_delay=0.8,
        ehlo_lines=2,
        ehlo_line_delay=0.8,
        starttls_delay=0.4,
        handshake_delay=0.7,
        tls_ehlo_drip=10,
    )
    for i in range(5):
        print(
            f"  deadline 4s, fires mid-STARTTLS-handshake, run {i + 1}: "
            f"{attempt(mod, certs, 'good', late)}"
        )


if __name__ == "__main__":
    if sys.argv[1] == "certs":
        make_certs(Path(sys.argv[2]))
    else:
        run(Path(sys.argv[2]), Path(sys.argv[3]))
