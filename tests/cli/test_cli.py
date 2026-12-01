"""The ``reno`` CLI: init, unit create, media add, assess, plan and show (Task 7A).

Every model is a ``FakeLlm`` patched in for ``build_model``; nothing reaches a provider.
"""

import json
import logging
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeLlm
from sqlalchemy import select

from reno_agents.agents import assessor as assessor_agent
from reno_agents.agents import planner as planner_agent
from reno_agents.config import Settings
from reno_agents.db.base import make_engine, make_session_factory
from reno_agents.db.models import Media, Unit

SAMPLE_INVENTORY = Path(__file__).resolve().parents[2] / "data" / "sample" / "inventory.csv"
Reno = Callable[..., Any]
Jpeg = Callable[[tuple[int, int, int]], bytes]


@pytest.fixture
def models(monkeypatch: pytest.MonkeyPatch) -> dict[str, FakeLlm]:
    """One FakeLlm per agent the CLI runs, plus a dummy key so the key check passes."""
    monkeypatch.setenv("GOOGLE_API_KEY", "dummy-key-for-tests")
    fakes = {"assessor": FakeLlm([]), "planner": FakeLlm([])}
    monkeypatch.setattr(assessor_agent, "build_model", lambda _name: fakes["assessor"])
    monkeypatch.setattr(planner_agent, "build_model", lambda _name: fakes["planner"])
    return fakes


def _photos(tmp_path: Path, jpeg: Jpeg) -> list[Path]:
    paths = []
    for name, colour in (("kitchen-1.jpg", (200, 40, 40)), ("kitchen-2.jpg", (40, 200, 40))):
        path = tmp_path / "photos" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(jpeg(colour))
        paths.append(path)
    return paths


def _planned_unit(
    reno: Reno, models: dict[str, FakeLlm], tmp_path: Path, jpeg: Jpeg
) -> dict[str, Any]:
    """init → unit create → media add → assess → plan with canned answers; returns ``show``."""
    assert reno("init").code == 0
    created = reno(
        "unit", "create", "U-101", "--label", "Unit 101",
        "--bedrooms", "2", "--bathrooms", "1.5", "--sq-ft", "850",
    )  # fmt: skip
    assert created.code == 0, created.err
    added = reno(
        "media", "add", "U-101", *map(str, _photos(tmp_path, jpeg)),
        "--phase", "before", "--room", "Kitchen", "--json",
    )  # fmt: skip
    assert added.code == 0, added.err
    media_ids = [m["media_id"] for m in json.loads(added.out)["stored"]]
    assert len(media_ids) == 2

    models["assessor"].responses.append(
        json.dumps(
            {
                "issues": [
                    {
                        "ref": "r1",
                        "room": "Kitchen",
                        "category": "paint",
                        "description": "Scuffed kitchen walls",
                        "severity": "moderate",
                        "est_quantity": "300",
                        "quantity_unit": "sq_ft",
                        "confidence": 0.9,
                        "evidence": [{"media_id": media_ids[0]}, {"media_id": media_ids[1]}],
                    },
                    {
                        "ref": "r2",
                        "room": "Kitchen",
                        "category": "appliance",
                        "description": "Invented evidence only",
                        "severity": "major",
                        "est_quantity": None,
                        "quantity_unit": None,
                        "confidence": 0.9,
                        "evidence": [{"media_id": "not-a-real-media-id"}],
                    },
                ]
            }
        )
    )
    assessed = reno("assess", "U-101")
    assert assessed.code == 0, assessed.err
    assert "paint" in assessed.out and "Kitchen" in assessed.out
    assert media_ids[0][:8] in assessed.out  # evidence ids are shown
    assert "Invented evidence only" not in assessed.out  # reconciliation dropped it

    issue_id = json.loads(reno("show", "U-101", "--json").out)["issues"][0]["id"]
    models["planner"].responses.append(
        json.dumps(
            {
                "lines": [
                    {
                        "issue_id": issue_id,
                        "description": "Repaint kitchen walls",
                        "tier": "medium",
                        "substitution_group": "PAINT-INT-WALL",
                        "procurement_note": None,
                        "task_code": "L-PNT-WALL",
                        "measured_qty": "300",
                        "qty_unit": "sq_ft",
                    }
                ]
            }
        )
    )
    planned = reno("plan", "U-101")
    assert planned.code == 0, planned.err
    out: dict[str, Any] = json.loads(reno("show", "U-101", "--json").out)
    return {"plan_out": planned.out, "show": out, "media_ids": media_ids}


def test_init_then_create_add_assess_plan_show_with_fake_model(
    reno: Reno, models: dict[str, FakeLlm], tmp_path: Path, jpeg: Jpeg, settings: Settings
) -> None:
    result = _planned_unit(reno, models, tmp_path, jpeg)

    # plan prints the tier, the code-computed costs and the tier total.
    plan_out = result["plan_out"]
    assert "MEDIUM" in plan_out
    assert "PNT-002" in plan_out  # the better-grade paint, picked by code
    assert "413.00" in plan_out  # 38.00 materials + 375.00 labor
    assert "Tier total" in plan_out

    show = result["show"]
    assert show["unit"]["code"] == "U-101"
    assert show["unit"]["stage"] == "planned"
    [issue] = show["issues"]
    assert issue["severity"] == "moderate"
    assert {e["media_id"] for e in issue["evidence"]} == set(result["media_ids"])
    [line] = show["lines"]
    assert (line["materials"], line["labor"], line["total"]) == ("38.00", "375.00", "413.00")
    assert show["totals"]["medium"] == "413.00"
    assert models["assessor"].responses == [] and models["planner"].responses == []

    # show (table) names the unit and stage too.
    table = reno("show", "U-101")
    assert table.code == 0
    assert "U-101" in table.out and "planned" in table.out

    # Everything was committed to the configured database under base_dir.
    db = settings.base_dir / "data" / "local" / "reno.sqlite3"
    assert db.exists()
    engine = make_engine(settings.effective_database_url)
    with make_session_factory(engine)() as s:
        assert s.scalar(select(Unit.stage).where(Unit.code == "U-101")) == "planned"
    engine.dispose()


def test_init_creates_media_root_and_prints_next_steps(reno: Reno, settings: Settings) -> None:
    result = reno("init")
    assert result.code == 0, result.err
    assert settings.resolve(settings.media_root).is_dir()
    assert "reno unit create" in result.out
    assert "GOOGLE_API_KEY" in result.out  # says the key is still needed
    again = reno("init")  # idempotent
    assert again.code == 0, again.err


def test_show_json_is_stable_and_has_decimal_strings(
    reno: Reno, models: dict[str, FakeLlm], tmp_path: Path, jpeg: Jpeg
) -> None:
    _planned_unit(reno, models, tmp_path, jpeg)
    first = reno("show", "U-101", "--json")
    second = reno("show", "U-101", "--json")
    assert first.code == 0 and first.out == second.out
    data = json.loads(first.out)
    assert list(data) == ["unit", "issues", "lines", "totals"]
    assert data["unit"]["bathrooms"] == "1.5"
    assert data["unit"]["bedrooms"] == 2
    issue = data["issues"][0]
    assert issue["est_quantity"] == "300"
    line = data["lines"][0]
    for key in ("measured_qty", "materials", "labor", "total"):
        assert isinstance(line[key], str), key
        Decimal(line[key])
    assert line["issue_id"] == issue["id"]
    assert data["totals"] == {"high": "0.00", "medium": "413.00", "low": "0.00", "all": "413.00"}


def test_media_add_reports_rejections_and_continues(
    reno: Reno, tmp_path: Path, jpeg: Jpeg, settings: Settings
) -> None:
    assert reno("init").code == 0
    assert reno("unit", "create", "U-7", "--label", "Unit 7").code == 0
    good = tmp_path / "good.jpg"
    good.write_bytes(jpeg((10, 20, 30)))
    text = tmp_path / "notes.jpg"
    text.write_text("just some text, not a photo")
    missing = tmp_path / "missing.jpg"

    result = reno("media", "add", "U-7", str(text), str(good), str(missing), "--phase", "before")
    assert result.code == 0, result.err
    assert "good.jpg" in result.out
    assert "unsupported file type" in result.out
    assert "missing.jpg" in result.out and "not found" in result.out

    again = reno("media", "add", "U-7", str(good), "--phase", "before", "--json")
    assert again.code == 0, again.err
    report = json.loads(again.out)
    assert report["stored"] == [] and len(report["duplicates"]) == 1
    assert report["duplicates"][0]["file"] == str(good)

    engine = make_engine(settings.effective_database_url)
    with make_session_factory(engine)() as s:
        assert len(s.scalars(select(Media)).all()) == 1
    engine.dispose()

    # Every file rejected: exit 1 with a one-line reason.
    none = reno("media", "add", "U-7", str(text), "--phase", "before")
    assert none.code == 1
    assert none.err.count("\n") == 1 and "no file was stored" in none.err


def test_cli_error_is_one_line_exit_1(reno: Reno, models: dict[str, FakeLlm]) -> None:
    assert reno("init").code == 0
    result = reno("assess", "NOPE")
    assert result.code == 1
    assert result.err == "reno: error: unit 'NOPE' not found\n"
    assert "Traceback" not in result.err

    # A service error comes through with the service's own message, on one line.
    assert reno("unit", "create", "U-1", "--label", "One").code == 0
    planned = reno("plan", "U-1")  # a draft unit can't be planned
    assert planned.code == 1
    assert planned.err.count("\n") == 1
    assert "'planner_run' is not allowed from stage 'draft'" in planned.err

    duplicate = reno("unit", "create", "U-1", "--label", "Again")
    assert duplicate.code == 1
    assert duplicate.err == "reno: error: a unit with code 'U-1' already exists\n"

    debug = reno("assess", "NOPE", "--debug")
    assert debug.code == 1
    assert "Traceback" in debug.err


def test_init_lists_reference_row_errors_on_one_line(
    reno: Reno, settings: Settings, tmp_path: Path
) -> None:
    rows = (SAMPLE_INVENTORY.read_text(encoding="utf-8").splitlines())[:3]
    bad = [rows[0], rows[1].replace(",28.00,", ",lots,"), rows[2].replace(",Y,", ",maybe,")]
    broken = tmp_path / "inventory.csv"
    broken.write_text("\n".join(bad) + "\n", encoding="utf-8")
    settings.inventory_csv = broken
    result = reno("init")
    assert result.code == 1
    assert result.err.count("\n") == 1
    assert "reference data has errors: inventory row 2" in result.err
    assert "; inventory row 3" in result.err


def test_commands_before_init_say_run_init(reno: Reno) -> None:
    result = reno("show", "U-1")
    assert result.code == 1
    assert result.err.count("\n") == 1
    assert "reno init" in result.err


def test_assess_without_key_exits_2_with_variable_name(reno: Reno) -> None:
    assert reno("init").code == 0
    assert reno("unit", "create", "U-2", "--label", "Two").code == 0
    result = reno("assess", "U-2")
    assert result.code == 2
    assert "GOOGLE_API_KEY" in result.err


def test_bad_usage_exits_2(reno: Reno) -> None:
    assert reno("media", "add", "U-1", "x.jpg", "--phase", "during").code == 2
    assert reno("unit", "create", "U-1", "--label", "L", "--bathrooms", "-1").code == 2
    assert reno().code == 2


# --- review findings (Task 7A re-check) ---------------------------------------------------------


class _ExplodingLlm(FakeLlm):
    async def generate_content_async(  # type: ignore[override]
        self, llm_request: Any, stream: bool = False
    ) -> Any:
        raise RuntimeError("provider exploded")
        yield  # pragma: no cover  (makes this an async generator)


def test_settings_error_names_the_variable_but_never_echoes_secrets(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RENO_APP_ENV", "prod")
    monkeypatch.setenv("RENO_SECRET_KEY", "weak")
    monkeypatch.setenv("RENO_SMTP_PASSWORD", "hunter2-not-real")
    from reno_agents.cli.main import main
    from reno_agents.config import get_settings

    get_settings.cache_clear()
    try:
        code = main(["show", "U-1"])
    finally:
        get_settings.cache_clear()
    err = capsys.readouterr().err
    assert code == 1
    assert err.count("\n") == 1
    assert "value:" not in err and "Value error," not in err
    assert "RENO_SECRET_KEY must" in err  # a cross-field error names its variable itself
    for secret in ("hunter2-not-real", "weak"):
        assert secret not in err


def test_settings_field_error_names_the_variable_not_its_value(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RENO_CURRENCY", "dollars")
    from reno_agents.cli.main import main
    from reno_agents.config import get_settings

    get_settings.cache_clear()
    try:
        code = main(["show", "U-1"])
    finally:
        get_settings.cache_clear()
    err = capsys.readouterr().err
    assert code == 1 and err.count("\n") == 1
    assert err.startswith("reno: error: settings: RENO_CURRENCY:") and "dollars" not in err


def test_model_failure_is_one_line_without_debug(
    reno: Reno,
    models: dict[str, FakeLlm],
    tmp_path: Path,
    jpeg: Jpeg,
    monkeypatch: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert reno("init").code == 0
    assert reno("unit", "create", "U-9", "--label", "Nine").code == 0
    photo = tmp_path / "a.jpg"
    photo.write_bytes(jpeg((5, 5, 5)))
    assert (
        reno("media", "add", "U-9", str(photo), "--phase", "before", "--room", "Kitchen").code == 0
    )
    monkeypatch.setattr(assessor_agent, "build_model", lambda _n: _ExplodingLlm([]))
    result = reno("assess", "U-9")
    assert result.code == 1
    assert result.err.count("\n") == 1, result.err[:500]
    assert result.err.startswith("reno: error:")
    assert "Traceback" not in result.err
    # ADK logs the failure with a traceback of its own; without --debug nothing of that is emitted
    # (a plain stderr capture can't see log records, so look at the records themselves).
    noisy = [r for r in caplog.records if r.levelno >= logging.WARNING and r.name != "reno_agents"]
    assert noisy == [], [(r.name, r.getMessage()[:80]) for r in noisy]
    assert logging.getLogger("google_adk").level != logging.CRITICAL  # level put back afterwards


def test_unit_create_race_gives_the_friendly_duplicate_message(
    reno: Reno, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import IntegrityError

    from reno_agents.cli import main as cli_main

    assert reno("init").code == 0

    def lost_race(*_a: object, **_k: object) -> None:
        raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed: units.code"))

    monkeypatch.setattr(cli_main, "create_unit", lost_race)
    result = reno("unit", "create", "U-5", "--label", "Five")
    assert result.code == 1
    assert result.err == "reno: error: a unit with code 'U-5' already exists\n"


def test_media_add_notes_an_unknown_room_and_cleans_file_names(
    reno: Reno, tmp_path: Path, jpeg: Jpeg
) -> None:
    assert reno("init").code == 0
    assert reno("unit", "create", "U-6", "--label", "Six").code == 0
    good = tmp_path / "garage.jpg"
    good.write_bytes(jpeg((50, 60, 70)))
    result = reno("media", "add", "U-6", str(good), "--phase", "before", "--room", "Garage")
    assert result.code == 0, result.err
    assert "Garage" in result.out and "stored as 'Other'" in result.out

    nasty = tmp_path / "evil\x1b[31mred.jpg"
    nasty.write_text("not a photo")
    shown = reno("media", "add", "U-6", str(nasty), str(good), "--phase", "before")
    assert shown.code == 0
    assert "\x1b" not in shown.out
    assert "\\x1b" in shown.out


def test_media_add_reads_only_a_header_of_a_non_media_file(
    reno: Reno, tmp_path: Path, jpeg: Jpeg, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reno_agents.cli import main as cli_main

    assert reno("init").code == 0
    assert reno("unit", "create", "U-8", "--label", "Eight").code == 0
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * 100_000)
    seen: list[int] = []
    real = cli_main.ingest_file

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(len(kwargs["data"]))
        return real(*args, **kwargs)

    monkeypatch.setattr(cli_main, "ingest_file", spy)
    result = reno("media", "add", "U-8", str(big), "--phase", "before")
    assert result.code == 1 and "unsupported file type" in result.out
    assert seen and max(seen) < 100


def test_too_many_files_is_one_line_exit_1(reno: Reno, settings: Settings, tmp_path: Path) -> None:
    settings.max_items_per_upload = 2
    assert reno("init").code == 0
    assert reno("unit", "create", "U-3", "--label", "Three").code == 0
    result = reno("media", "add", "U-3", "a.jpg", "b.jpg", "c.jpg", "--phase", "before")
    assert result.code == 1
    assert result.err == "reno: error: too many files: at most 2 per upload, got 3\n"


def test_database_behind_in_revision_says_run_init(reno: Reno, settings: Settings) -> None:
    from alembic import command

    from reno_agents.cli import main as cli_main

    assert reno("init").code == 0
    command.downgrade(cli_main._alembic_config(settings.effective_database_url), "0002")
    result = reno("show", "U-1")
    assert result.code == 1
    assert "revision 0002" in result.err and "reno init" in result.err
    assert reno("init").code == 0  # init brings it forward again
