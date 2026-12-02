"""P3 re-check, core: process start-up with valid and invalid settings (reno-worker, reno-web, the
CLIs), as real subprocesses: exit codes, one-line messages, and no secret value ever printed.
"""

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

REPO = Path(__file__).resolve().parents[2]
SECRET = "SuperSecretValue123456789"
ENTRY = {
    "worker": "from reno_agents.jobs.worker import main; main()",
    "web": "from reno_agents.web.app import main; main()",
}


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("RENO_")}
    env.pop("GOOGLE_API_KEY", None)
    env.pop("GEMINI_API_KEY", None)
    env["RENO_DATABASE_URL"] = f"sqlite:///{tmp_path / 's.sqlite3'}"
    env["RENO_MEDIA_ROOT"] = str(tmp_path / "media")
    env.update(extra)
    return env


def _run(entry: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", ENTRY[entry]], cwd=REPO, env=env, capture_output=True, text=True,
        timeout=60,
    )  # fmt: skip


BAD = {
    "weak_prod_key": {"RENO_APP_ENV": "prod", "RENO_SECRET_KEY": SECRET[:6]},
    "bad_int": {"RENO_BATCH_MAX_ITEMS": f"x{SECRET}"},
    "zero_limit": {"RENO_MAX_BATCHES_PER_RUN": "0"},
    "bad_media_cap": {"RENO_MAX_MEDIA_PER_UNIT_PHASE": f"-{SECRET}"},
    "bad_tz": {"RENO_TIMEZONE": f"Mars/{SECRET}"},
    "bad_holiday": {"RENO_HOLIDAYS": f"2026-13-{SECRET}"},
    "bad_port": {"RENO_SMTP_HOST": "h", "RENO_SMTP_PASSWORD": SECRET, "RENO_SMTP_PORT": "x"},
    "bad_host_newline": {"RENO_WEB_HOST": "a\nb"},
}


@pytest.mark.parametrize("entry", ["worker", "web"])
@pytest.mark.parametrize("case", sorted(BAD))
def test_invalid_settings_exit_nonzero_with_one_line_and_no_value(
    tmp_path: Path, entry: str, case: str
) -> None:
    got = _run(entry, _env(tmp_path, **BAD[case]))
    text = got.stdout + got.stderr
    assert got.returncode != 0
    assert "Traceback" not in text, text[-600:]
    assert SECRET not in text
    assert len([ln for ln in text.splitlines() if ln.strip()]) == 1, text
    assert "RENO_" in text or "secret_key" in text


@pytest.mark.xfail(
    strict=True,
    reason="P3RC-FCORE-5: an unparseable RENO_DATABASE_URL is read after the settings check, so "
    "reno-worker / reno-web die with a Python traceback instead of the one-line 'settings:' error "
    "(no secret is printed)",
)
@pytest.mark.parametrize("entry", ["worker", "web"])
def test_an_unparseable_database_url_is_a_one_line_settings_error(
    tmp_path: Path, entry: str
) -> None:
    got = _run(entry, _env(tmp_path, RENO_DATABASE_URL=f"not a url {SECRET}"))
    text = got.stdout + got.stderr
    assert got.returncode != 0 and SECRET not in text
    assert "Traceback" not in text, text[-400:]


def _wait_for(proc: subprocess.Popen[str], needle: str, secs: float) -> bool:
    import selectors

    sel = selectors.DefaultSelector()
    assert proc.stdout is not None
    sel.register(proc.stdout, selectors.EVENT_READ)
    end = time.monotonic() + secs
    seen = ""
    while time.monotonic() < end:
        if sel.select(0.2):
            line = proc.stdout.readline()
            seen += line
            if needle in seen:
                return True
        if proc.poll() is not None:
            break
    return False


def test_the_worker_starts_on_a_migrated_database_and_stops_cleanly_on_sigterm(
    tmp_path: Path,
) -> None:
    env = _env(tmp_path)
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", env["RENO_DATABASE_URL"])
    command.upgrade(cfg, "head")
    proc = subprocess.Popen([sys.executable, "-c", ENTRY["worker"]], cwd=REPO, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)  # fmt: skip
    try:
        assert _wait_for(proc, "started; job kinds", 30)
        time.sleep(1.0)
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=30)
        assert proc.returncode == 0
        assert " stopped" in out  # (the ADK logs a traceback for the keyless daily run: not ours)
    finally:
        if proc.poll() is None:
            proc.kill()


def test_the_web_app_listens_on_loopback_in_dev(tmp_path: Path) -> None:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    env = _env(tmp_path, PORT=str(port))
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", env["RENO_DATABASE_URL"])
    command.upgrade(cfg, "head")
    proc = subprocess.Popen([sys.executable, "-c", ENTRY["web"]], cwd=REPO, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)  # fmt: skip
    try:
        assert _wait_for(proc, f"http://127.0.0.1:{port}", 30)
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
