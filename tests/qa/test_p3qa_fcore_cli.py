"""P3 functional QA (core): the ``reno`` agent-first CLI and ``reno-admin`` (Tasks 2 and 7A).

In-process through ``main(argv, settings=...)``; no model is ever called (keys are unset, and
``assess``/``plan`` must refuse with exit 2 before touching the database).
"""

import io
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from PIL import Image

from reno_agents.cli.main import main as reno_main
from reno_agents.config import Settings
from reno_agents.web.cli import main as admin_main

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
PW = "a long admin passphrase"
KEY_VARS = ("GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY")  # fmt: skip


@dataclass
class Out:
    code: int
    out: str
    err: str


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_") or name in KEY_VARS:
            monkeypatch.delenv(name)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        base_dir=tmp_path,
        database_url="sqlite:///./data/local/reno.sqlite3",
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
    def run(*argv: str, stdin: str = PW + "\n") -> Out:
        capsys.readouterr()
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        code = admin_main(list(argv), settings=settings)
        got = capsys.readouterr()
        return Out(code, got.out, got.err)

    return run


def _photo(path: Path, colour: tuple[int, int, int]) -> Path:
    buf = io.BytesIO()
    Image.new("RGB", (32, 24), colour).save(buf, format="JPEG")
    path.write_bytes(buf.getvalue())
    return path


def _one_line_error(result: Out) -> None:
    assert result.code == 1
    assert result.out == "" or result.out.endswith("\n")
    lines = [ln for ln in result.err.splitlines() if ln.strip()]
    assert len(lines) == 1 and "Traceback" not in result.err


def test_init_is_idempotent_and_json_is_stable(reno: Callable[..., Out]) -> None:
    first = reno("init", "--json")
    second = reno("init", "--json")
    assert first.code == second.code == 0
    a, b = json.loads(first.out), json.loads(second.out)
    assert a == b and a["revision"] == "0003"
    assert a["missing_keys"] == ["GOOGLE_API_KEY"]


def test_full_offline_path_and_show_json(
    reno: Callable[..., Out], settings: Settings, tmp_path: Path
) -> None:
    assert reno("init").code == 0
    created = reno("unit", "create", "U-1", "--label", "Unit 1", "--bathrooms", "1.5", "--json")
    assert created.code == 0 and json.loads(created.out)["bathrooms"] == "1.5"
    photo = _photo(tmp_path / "a.jpg", (10, 20, 30))
    (tmp_path / "b.txt").write_text("hello", encoding="utf-8")

    files = [str(photo), str(tmp_path / "b.txt"), str(tmp_path / "missing.jpg")]
    added = reno("media", "add", "U-1", *files, "--phase", "before", "--room", "kitchen", "--json")
    view = json.loads(added.out)
    assert added.code == 0
    assert [m["room"] for m in view["stored"]] == ["Kitchen"]
    assert [r["reason"] for r in view["rejected"]] == [
        "unsupported file type (allowed: JPEG, PNG, HEIC, MP4, MOV)",
        "file not found",
    ]
    again = json.loads(reno("media", "add", "U-1", str(photo), "--phase", "before", "--json").out)
    assert again["stored"] == [] and len(again["duplicates"]) == 1
    # The same bytes as after evidence: a new row (dedupe is per phase).
    after = json.loads(reno("media", "add", "U-1", str(photo), "--phase", "after", "--json").out)
    assert (
        len(after["stored"]) == 1
        and after["stored"][0]["media_id"] != view["stored"][0]["media_id"]
    )

    shown = reno("show", "U-1", "--json")
    data = json.loads(shown.out)
    assert data["totals"] == {"high": "0.00", "medium": "0.00", "low": "0.00", "all": "0.00"}
    assert data["unit"]["stage"] == "draft"
    assert reno("show", "U-1", "--json").out == shown.out  # stable


def test_model_commands_without_key_exit_2_before_any_work(reno: Callable[..., Out]) -> None:
    assert reno("init").code == 0
    for cmd in ("assess", "plan"):
        result = reno(cmd, "NOPE")
        assert result.code == 2 and "GOOGLE_API_KEY" in result.err and result.out == ""


@pytest.mark.parametrize(
    "argv",
    [
        ("show", "NOPE"),
        ("media", "add", "NOPE", "/nonexistent.jpg", "--phase", "before"),
        ("unit", "create", "U-1", "--label", "again"),
    ],
)
def test_errors_are_one_line_exit_1(reno: Callable[..., Out], argv: tuple[str, ...]) -> None:
    assert reno("init").code == 0
    assert reno("unit", "create", "U-1", "--label", "first").code == 0
    _one_line_error(reno(*argv))


def test_media_add_with_nothing_stored_exits_1(reno: Callable[..., Out], tmp_path: Path) -> None:
    assert reno("init").code == 0
    assert reno("unit", "create", "U-1", "--label", "x").code == 0
    (tmp_path / "b.txt").write_text("hello", encoding="utf-8")
    result = reno("media", "add", "U-1", str(tmp_path / "b.txt"), "--phase", "after")
    assert result.code == 1 and "no file was stored" in result.err


@pytest.mark.parametrize(
    "argv",
    [
        ("unit", "create", "", "--label", "x"),
        ("unit", "create", "U 2", "--label", "x"),
        ("unit", "create", "U-3", "--label", ""),
        ("unit", "create", "U-4", "--label", "x", "--bedrooms", "-1"),
        ("unit", "create", "U-5", "--label", "x", "--bathrooms", "NaN"),
        ("unit", "create", "U-6", "--label", "x", "--bathrooms", "1e400"),
        ("media", "add", "U-1", "f.jpg", "--phase", "during"),
    ],
)
def test_bad_usage_exits_2(reno: Callable[..., Out], argv: tuple[str, ...]) -> None:
    assert reno(*argv).code == 2


def test_commands_before_init_say_run_init(reno: Callable[..., Out]) -> None:
    result = reno("show", "U-1")
    _one_line_error(result)
    assert "reno init" in result.err


# --- reno-admin -------------------------------------------------------------------------------


def test_admin_before_migration_is_one_line(admin: Callable[..., Out]) -> None:
    result = admin("create-admin", "--email", "a@example.com", "--name", "A", "--password-stdin")
    _one_line_error(result)
    assert "alembic upgrade head" in result.err


def test_admin_create_then_set_password_case_insensitive(
    admin: Callable[..., Out], reno: Callable[..., Out]
) -> None:
    assert reno("init").code == 0
    made = admin("create-admin", "--email", "A@Example.com", "--name", "A", "--password-stdin")
    assert made.code == 0 and PW not in made.out + made.err
    _one_line_error(
        admin("create-admin", "--email", "a@EXAMPLE.com", "--name", "A", "--password-stdin")
    )
    reset = admin("set-password", "--email", "A@EXAMPLE.COM", "--password-stdin",
                  stdin="another long password\n")  # fmt: skip
    assert reset.code == 0 and "a@example.com" in reset.out
    _one_line_error(admin("set-password", "--email", "z@example.com", "--password-stdin"))
    _one_line_error(admin("set-password", "--email", "a@example.com", "--password-stdin", stdin=""))
    _one_line_error(
        admin("create-admin", "--email", "not-an-email", "--name", "B", "--password-stdin")
    )


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-FCORE-6: reno-admin on a database still at 0002 (Phase 2 install, not migrated) "
    "fails with a bare 'database error (OperationalError)' instead of saying to run the migration",
)
def test_admin_on_an_unmigrated_phase2_database_says_to_migrate(
    admin: Callable[..., Out], settings: Settings
) -> None:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", settings.effective_database_url)
    command.upgrade(cfg, "0002")
    result = admin("create-admin", "--email", "a@example.com", "--name", "A", "--password-stdin")
    _one_line_error(result)
    assert "upgrade" in result.err or "reno init" in result.err
