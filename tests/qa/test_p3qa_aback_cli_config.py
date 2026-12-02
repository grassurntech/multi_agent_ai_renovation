"""Phase 3 adversarial QA (backend): the ``reno`` / ``reno-admin`` CLIs and settings.

Attacks: a database password reaching stderr, terminal control sequences in ``--json`` output,
passwords on the command line or echoed in errors, ``reno demo`` pointed through a link at its own
folder, and production settings with guessable secrets.
"""

import io
import json
import os
from pathlib import Path

import pytest
from PIL import Image
from pydantic import ValidationError

from reno_agents.cli.main import main as reno_main
from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine
from reno_agents.web.cli import main as admin_main

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
CANARY = "CANARY-7f3a"
KEY_VARS = ("GOOGLE_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_") or name in KEY_VARS:
            monkeypatch.delenv(name)


def _settings(tmp_path: Path, **kw: object) -> Settings:
    base: dict[str, object] = {
        "base_dir": tmp_path,
        "database_url": "sqlite:///./data/local/reno.sqlite3",
        "inventory_csv": SAMPLE / "inventory.csv",
        "labor_csv": SAMPLE / "labor_rates.csv",
        "tier_rules_path": REPO / "config" / "tier_rules.toml",
    }
    base.update(kw)
    return Settings(**base)  # type: ignore[arg-type]


# --- secrets never reach stderr (held) ----------------------------------------------------------


@pytest.mark.parametrize("argv", [["init"], ["show", "U-1"], ["show", "U-1", "--json"]])
@pytest.mark.parametrize(
    "url",
    [
        f"postgresql://reno:{CANARY}@127.0.0.1:1/reno",
        f"postgresql+psycopg://reno:{CANARY}@127.0.0.1:1/reno",
        f"mysql://reno:{CANARY}@127.0.0.1:1/reno",
        f"postgresql://reno:{CANARY}@127.0.0.1:notaport/reno",
    ],
)
def test_database_password_never_reaches_cli_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], argv: list[str], url: str
) -> None:
    code = reno_main(argv, settings=_settings(tmp_path, database_url=url))
    out = capsys.readouterr()
    assert code != 0
    assert CANARY not in out.out + out.err
    assert "Traceback" not in out.err


def test_settings_errors_never_echo_secret_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RENO_APP_ENV", "prod")
    monkeypatch.setenv("RENO_SECRET_KEY", CANARY)
    monkeypatch.setenv("RENO_CRON_TOKEN", CANARY)
    monkeypatch.setenv("RENO_SMTP_PORT", CANARY)
    from reno_agents.config import get_settings

    get_settings.cache_clear()
    try:
        code = reno_main(["show", "U-1"])
    finally:
        get_settings.cache_clear()
    out = capsys.readouterr()
    assert code == 1
    assert CANARY not in out.out + out.err


# --- --json output is safe to pipe and to show (held) ------------------------------------------


def test_json_output_escapes_control_characters_from_file_names(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _settings(tmp_path)
    assert reno_main(["init"], settings=settings) == 0
    assert reno_main(["unit", "create", "U-1", "--label", "One"], settings=settings) == 0
    good = tmp_path / "ok\x1b]0;pwned\x07.jpg"
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (1, 2, 3)).save(buf, format="JPEG")
    good.write_bytes(buf.getvalue())
    capsys.readouterr()
    code = reno_main(
        [
            "media",
            "add",
            "U-1",
            str(good),
            "--phase",
            "before",
            "--room",
            "\x1b[2Jkitchen",
            "--json",
        ],
        settings=settings,
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "\x1b" not in out and "\x07" not in out
    data = json.loads(out)
    assert data["stored"][0]["file"].endswith("ok\x1b]0;pwned\x07.jpg")


def test_media_add_never_opens_fifos_devices_or_huge_sparse_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _settings(tmp_path)
    assert reno_main(["init"], settings=settings) == 0
    assert reno_main(["unit", "create", "U-1", "--label", "One"], settings=settings) == 0
    fifo = tmp_path / "pipe.jpg"
    os.mkfifo(fifo)  # opening it would block forever
    sparse = tmp_path / "huge.mp4"
    with sparse.open("wb") as fh:
        fh.write(b"\x00\x00\x00\x18ftypisom")
        fh.truncate(10 * 1024**3)  # 10 GB, sparse: reading it would exhaust memory
    capsys.readouterr()
    argv = ["media", "add", "U-1", str(fifo), "/dev/zero", str(sparse), "--phase", "before"]
    code = reno_main([*argv, "--json"], settings=settings)
    out = json.loads(capsys.readouterr().out)
    assert code == 1
    assert not out["stored"] and len(out["rejected"]) == 3


# --- reno-admin password handling (held) -------------------------------------------------------


@pytest.fixture
def admin_settings(tmp_path: Path) -> Settings:
    url = f"sqlite:///{tmp_path / 'admin.db'}"
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    return Settings(database_url=url)


def test_reno_admin_has_no_password_argument(
    admin_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["create-admin", "--email", "a@example.com", "--name", "A", "--password", CANARY * 3]
    with pytest.raises(SystemExit) as exc:
        admin_main(argv, settings=admin_settings)
    assert exc.value.code == 2
    assert CANARY not in capsys.readouterr().out


@pytest.mark.parametrize("password", [CANARY, CANARY + "\x00" + "x" * 20, "x" * 5000 + CANARY])
def test_reno_admin_never_echoes_a_refused_password(
    admin_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: str,
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(password + "\n"))
    argv = ["create-admin", "--email", "a@example.com", "--name", "A", "--password-stdin"]
    code = admin_main(argv, settings=admin_settings)
    out = capsys.readouterr()
    assert CANARY not in out.out + out.err
    assert code in (0, 1)


# --- reno demo never writes through a link (held) ----------------------------------------------


def test_demo_photos_link_into_the_demo_folder_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _settings(tmp_path)
    demo = tmp_path / "data" / "local" / "demo"
    demo.mkdir(parents=True)
    (demo / ".reno-demo").write_text("x")
    (demo / "keep.jpg").write_bytes(b"x")
    link = tmp_path / "photos-link"
    link.symlink_to(demo, target_is_directory=True)
    code = reno_main(["demo", "--fake", "--photos", str(link)], settings=settings)
    assert code == 1
    assert (demo / "keep.jpg").exists()


def test_demo_refuses_a_linked_demo_folder(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "media").mkdir()  # looks like a demo leftover
    (victim / "media" / "precious.txt").write_text(CANARY)
    (tmp_path / "data" / "local").mkdir(parents=True)
    (tmp_path / "data" / "local" / "demo").symlink_to(victim, target_is_directory=True)
    assert reno_main(["demo", "--fake"], settings=settings) == 1
    assert (victim / "media" / "precious.txt").read_text() == CANARY


# --- production settings ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    ["changeme", "changeme" * 5, " " * 40, "a" * 64, "abababababababababababababababab", "x" * 31],
)
def test_prod_refuses_default_short_or_repetitive_secret(key: str) -> None:
    with pytest.raises(ValidationError):
        Settings(app_env="prod", secret_key=key)


def _misconfigured_prod(monkeypatch: pytest.MonkeyPatch) -> None:
    """A prod deploy with one mistake (short secret key) and real secrets in the environment."""
    monkeypatch.setenv("RENO_APP_ENV", "prod")
    monkeypatch.setenv("RENO_SECRET_KEY", "too-short")
    monkeypatch.setenv("RENO_SMTP_PASSWORD", f"smtp-{CANARY}")


@pytest.mark.parametrize("entry", ["reno-admin", "reno-worker", "reno-web"])
def test_startup_settings_error_never_prints_secrets(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], entry: str
) -> None:
    from reno_agents.config import get_settings
    from reno_agents.jobs import worker
    from reno_agents.web import app as web_app

    _misconfigured_prod(monkeypatch)
    run = {
        "reno-admin": lambda: admin_main(["set-password", "--email", "a@example.com"]),
        "reno-worker": worker.main,
        "reno-web": web_app.main,
    }[entry]
    get_settings.cache_clear()
    shown = ""
    try:
        run()
    except (Exception, SystemExit) as exc:  # what the process would print (traceback or message)
        # Changed from the QA original (M9 fix): the entry points now exit with a one-line message
        # (SystemExit) instead of a traceback, so that is caught too.
        shown = f"{type(exc).__name__}: {exc}"
    finally:
        get_settings.cache_clear()
    out = capsys.readouterr()
    everything = shown + out.out + out.err
    assert CANARY not in everything
    assert "RENO_SECRET_KEY" in everything  # it still says which variable is wrong


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-ABACK-5: the prod secret check counts length and distinct characters only; "
    "a dictionary phrase repeated to 32 characters passes",
)
@pytest.mark.parametrize("key", ["password1password1password1passw", "Password123!" * 3])
def test_prod_refuses_a_guessable_secret(key: str) -> None:
    with pytest.raises(ValidationError):
        Settings(app_env="prod", secret_key=key)
