"""P3 re-check adversarial QA (backend): a start-up with broken settings must not print a secret.

Each entry point (``reno``, ``reno-admin``, ``reno-worker``, ``reno-web``, ``alembic``) is run as a
real subprocess with planted canary values in the secret variables and one broken setting, and its
whole stdout+stderr (traceback included) is searched for the canaries.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
C1, C2, C3, C4 = "CANARY-7f3a-KEY", "CANARY-7f3a-SMTP", "CANARY-7f3a-CRON", "CANARY-7f3a-DB"
CANARIES = (C1, C2, C3, C4)

ENTRY = {
    "reno": "from reno_agents.cli.main import main; raise SystemExit(main(['show', 'U-1']))",
    "reno-admin": (
        "from reno_agents.web.cli import main; "
        "raise SystemExit(main(['set-password', '--email', 'a' '@b.com', '--password-stdin']))"
    ),
    "reno-worker": "from reno_agents.jobs.worker import main; main()",
    "reno-web": "from reno_agents.web.app import main; main()",
    "alembic": (
        "import sys; from alembic.config import main; "
        "main(argv=['-c', 'alembic.ini', 'upgrade', 'head'])"
    ),
}

# One broken setting each, with every secret variable carrying a canary.
BROKEN = {
    "prod_weak_key": {"RENO_APP_ENV": "prod", "RENO_SECRET_KEY": C1},
    "prod_default_key_in_caps": {"RENO_APP_ENV": "prod", "RENO_SECRET_KEY": "CHANGEME" + C1},
    "port_is_the_password": {"RENO_SMTP_PORT": C2},
    "bad_timezone": {"RENO_TIMEZONE": C3},
    "bad_hour": {"RENO_DAILY_RUN_HOUR": C3},
    "holidays_junk": {"RENO_HOLIDAYS": C3},
    "holidays_json_junk": {"RENO_HOLIDAYS": f'["{C3}"'},
    "workdays_junk": {"RENO_WORKDAYS": C2},
    "starttls_junk": {"RENO_SMTP_STARTTLS": C2},
    "from_with_newline": {"RENO_SMTP_FROM": f"{C2}\nBcc: x@y.z"},
    "public_url_control": {"RENO_PUBLIC_URL": f"http://{C3}\x07"},
    "db_url_not_a_url": {"RENO_DATABASE_URL": C4},
    "db_url_bad_port": {"RENO_DATABASE_URL": f"postgresql://reno:{C4}@127.0.0.1:notaport/reno"},
    "db_url_no_driver": {"RENO_DATABASE_URL": f"nosuchdriver://reno:{C4}@127.0.0.1/reno"},
    "db_url_pg_no_driver": {"RENO_DATABASE_URL": f"postgresql://reno:{C4}@127.0.0.1:1/reno"},
    "model_limit_junk": {"RENO_MAX_BATCHES_PER_RUN": C1, "RENO_MAX_MEDIA_PER_UNIT_PHASE": "-1"},
    "web_host_junk": {"RENO_WEB_HOST": f"{C3}\n"},
}
SECRETS = {
    "RENO_SECRET_KEY": C1,
    "RENO_SMTP_PASSWORD": C2,
    "RENO_CRON_TOKEN": C3,
}


def _run(entry: str, extra: dict[str, str], tmp_path: Path) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("RENO_")}
    env.update({"RENO_BASE_DIR": str(tmp_path), "PORT": "18999", "PYTHONDONTWRITEBYTECODE": "1"})
    env.update(SECRETS)  # canaries in the secrets, whichever the broken setting is
    env.update(extra)
    if "RENO_DATABASE_URL" not in env:
        env["RENO_DATABASE_URL"] = f"sqlite:///{tmp_path / 'x.sqlite3'}?{C4}=1"
    try:
        done = subprocess.run(
            [sys.executable, "-c", ENTRY[entry]],
            cwd=REPO if entry == "alembic" else tmp_path,
            env=env,
            input="Correct-horse-battery-9\n",
            capture_output=True,
            text=True,
            timeout=25,
        )
        return done.stdout + done.stderr
    except subprocess.TimeoutExpired as exc:  # a server or worker that started: it ran fine
        out = (exc.stdout or b"") + (exc.stderr or b"")
        return out.decode("utf-8", "replace") if isinstance(out, bytes) else out


@pytest.mark.parametrize("entry", list(ENTRY))
@pytest.mark.parametrize("name", list(BROKEN))
def test_a_broken_setting_never_prints_a_secret(entry: str, name: str, tmp_path: Path) -> None:
    out = _run(entry, BROKEN[name], tmp_path)
    for canary in CANARIES:
        assert canary not in out, f"{entry} / {name} printed {canary}:\n{out[-1500:]}"


@pytest.mark.parametrize("entry", ["reno", "reno-admin", "reno-worker", "reno-web"])
def test_a_broken_setting_ends_with_a_short_message_not_a_traceback(
    entry: str, tmp_path: Path
) -> None:
    out = _run(entry, {"RENO_APP_ENV": "prod", "RENO_SECRET_KEY": C1}, tmp_path)
    assert "Traceback" not in out, out[-1500:]
    assert "RENO_SECRET_KEY" in out  # names the variable


def test_alembic_with_a_broken_setting_names_the_variable_only(tmp_path: Path) -> None:
    out = _run("alembic", {"RENO_TIMEZONE": C3}, tmp_path)
    assert C3 not in out
    assert "RENO_TIMEZONE" in out
