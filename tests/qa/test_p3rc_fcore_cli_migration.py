"""P3 re-check, core: ``reno`` / ``reno-admin`` on migrated, old-revision and unmigrated databases,
and migrations up/down/up (one head, 0005 since the testing follow-ups).
"""

import io
import json
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from PIL import Image

from reno_agents.cli.main import main as reno_main
from reno_agents.config import Settings
from reno_agents.web.cli import main as admin_main

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
PW = "a long admin passphrase"


@dataclass
class Out:
    code: int
    out: str
    err: str


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_") or name in ("GOOGLE_API_KEY", "GEMINI_API_KEY"):
            monkeypatch.delenv(name)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url=f"sqlite:///{tmp_path / 'cli.sqlite3'}",
        media_root=tmp_path / "media",
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
    )


@pytest.fixture
def reno(settings: Settings, capsys: pytest.CaptureFixture[str]) -> Callable[..., Out]:
    def run(*argv: str) -> Out:
        capsys.readouterr()
        code = reno_main(list(argv), settings=settings)
        got = capsys.readouterr()
        return Out(code, got.out, got.err)

    return run


@pytest.fixture
def admin(
    settings: Settings, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Out]:
    def run(*argv: str) -> Out:
        capsys.readouterr()
        monkeypatch.setattr("sys.stdin", io.StringIO(PW + "\n"))
        code = admin_main(list(argv), settings=settings)
        got = capsys.readouterr()
        return Out(code, got.out, got.err)

    return run


def _cfg(settings: Settings) -> Config:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", settings.database_url)
    return cfg


def _revision(settings: Settings) -> str | None:
    path = settings.database_url.removeprefix("sqlite:///")
    con = sqlite3.connect(path)
    try:
        row = con.execute("select version_num from alembic_version").fetchone()
        return row[0] if row else None
    except sqlite3.OperationalError:
        return None
    finally:
        con.close()


def _jpeg(path: Path, colour: tuple[int, int, int]) -> Path:
    buf = io.BytesIO()
    Image.new("RGB", (32, 24), colour).save(buf, format="JPEG")
    path.write_bytes(buf.getvalue())
    return path


def test_there_is_one_head_0005() -> None:
    script = ScriptDirectory.from_config(Config(str(REPO / "alembic.ini")))
    assert script.get_heads() == ["0005"]


def test_up_down_up_up_is_stable_and_keeps_the_head(settings: Settings) -> None:
    cfg = _cfg(settings)
    command.upgrade(cfg, "head")
    assert _revision(settings) == "0005"
    command.downgrade(cfg, "0002")
    assert _revision(settings) == "0002"
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    command.upgrade(cfg, "head")  # again: a no-op
    assert _revision(settings) == "0005"
    path = settings.database_url.removeprefix("sqlite:///")
    con = sqlite3.connect(path)
    try:
        assert con.execute("pragma foreign_key_check").fetchall() == []
        assert con.execute("pragma integrity_check").fetchone() == ("ok",)
    finally:
        con.close()


def test_init_upgrades_an_old_revision_and_keeps_its_rows(
    settings: Settings, reno: Callable[..., Out], tmp_path: Path
) -> None:
    cfg = _cfg(settings)
    command.upgrade(cfg, "0002")
    path = settings.database_url.removeprefix("sqlite:///")
    con = sqlite3.connect(path)
    values: dict[str, object] = {"id": "u1", "code": "OLD-1", "label": "old", "stage": "draft"}
    for _cid, name, ctype, notnull, default, _pk in con.execute("pragma table_info(units)"):
        if name not in values and notnull and default is None:
            values[name] = (
                "2026-01-01 00:00:00" if "TIME" in ctype.upper() or name.endswith("_at") else 0
            )
    cols = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    con.execute(f"insert into units ({cols}) values ({marks})", list(values.values()))
    con.commit()
    con.close()
    shown = reno("show", "OLD-1")
    assert shown.code == 1 and "Traceback" not in shown.err
    assert "init" in shown.err or "migrat" in shown.err or "upgrade" in shown.err, shown.err
    first = reno("init", "--json")
    assert first.code == 0, first.err
    assert json.loads(first.out)["revision"] == "0005"
    assert _revision(settings) == "0005"
    again = reno("show", "OLD-1", "--json")
    assert again.code == 0, again.err
    assert json.loads(again.out)["unit"]["code"] == "OLD-1"


def test_commands_on_an_unmigrated_database_say_so_in_one_line(
    reno: Callable[..., Out], settings: Settings
) -> None:
    for argv in (
        ("show", "X"),
        ("unit", "create", "U-1", "--label", "x"),
        ("assess", "X"),
        ("plan", "X"),
        ("media", "add", "X", "nothing.jpg", "--phase", "before"),
    ):
        got = reno(*argv)
        assert got.code in (1, 2), (argv, got)
        assert "Traceback" not in got.err, (argv, got.err)
    assert _revision(settings) is None  # nothing was created by a failed command


def test_admin_on_an_unmigrated_database(admin: Callable[..., Out], settings: Settings) -> None:
    got = admin("create-admin", "--email", "a@example.com", "--name", "A", "--password-stdin")
    assert got.code == 1 and "Traceback" not in got.err
    assert "no tables" in got.err


def test_admin_on_an_old_revision_does_not_crash(
    admin: Callable[..., Out], settings: Settings
) -> None:
    """At 0002 the ``users`` table exists but lacks the 0003 columns: say "upgrade", not a
    driver error."""
    command.upgrade(_cfg(settings), "0002")
    got = admin("create-admin", "--email", "a@example.com", "--name", "A", "--password-stdin")
    assert got.code == 1, got
    assert "Traceback" not in got.err
    assert len([ln for ln in got.err.splitlines() if ln.strip()]) == 1, got.err


def test_admin_create_and_reset_on_a_migrated_database(
    admin: Callable[..., Out], settings: Settings
) -> None:
    command.upgrade(_cfg(settings), "head")
    made = admin(
        "create-admin", "--email", "Boss@Example.com", "--name", "Boss", "--password-stdin"
    )
    assert made.code == 0, made.err
    bad = admin("create-admin", "--email", "evil.example:pm@example.com", "--name", "E",
                "--password-stdin")  # fmt: skip
    assert bad.code == 1 and "valid email" in bad.err, bad
    reset = admin("set-password", "--email", " BOSS@example.com ", "--password-stdin")
    assert reset.code == 0, reset.err


def test_the_cli_runs_a_whole_offline_unit_on_a_migrated_file_db(
    reno: Callable[..., Out], settings: Settings, tmp_path: Path
) -> None:
    assert reno("init").code == 0
    assert reno("unit", "create", "U-9", "--label", "nine").code == 0
    photo = _jpeg(tmp_path / "k.jpg", (30, 60, 90))
    added = reno("media", "add", "U-9", str(photo), "--phase", "before", "--room", "Kitchen",
                 "--json")  # fmt: skip
    assert added.code == 0 and len(json.loads(added.out)["stored"]) == 1
    # No model key: assess refuses before touching the database, with exit 2.
    assert reno("assess", "U-9").code == 2
