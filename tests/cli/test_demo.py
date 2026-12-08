"""``reno demo``: the whole flow on a throwaway database, offline with ``--fake`` (Task 7A)."""

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from google.adk.models.google_llm import Gemini
from google.adk.models.llm_request import LlmRequest
from google.genai import types
from sqlalchemy import select

from reno_agents.agents import assessor as assessor_agent
from reno_agents.agents import planner as planner_agent
from reno_agents.agents import runtime
from reno_agents.agents.assessor import AssessorOutput
from reno_agents.agents.planner import PlannerOutput
from reno_agents.cli.demo import DEMO_DIR, DemoLlm, missing_key_vars
from reno_agents.config import Settings
from reno_agents.db.base import make_engine, make_session_factory
from reno_agents.db.models import Issue, ScopeLine, Unit

Reno = Callable[..., Any]
Jpeg = Callable[[tuple[int, int, int]], bytes]


def _no_real_model(*_args: object, **_kwargs: object) -> Any:
    raise AssertionError("the fake demo must never build or call a real model")


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """``build_model`` raises if called, and so does a real Gemini call."""
    monkeypatch.setattr(runtime, "build_model", _no_real_model)
    monkeypatch.setattr(assessor_agent, "build_model", _no_real_model)
    monkeypatch.setattr(planner_agent, "build_model", _no_real_model)
    monkeypatch.setattr(Gemini, "generate_content_async", _no_real_model)


def _demo_db(settings: Settings) -> Path:
    return settings.resolve(DEMO_DIR) / "demo.sqlite3"


def test_demo_fake_runs_offline_and_labels_output(
    reno: Reno, settings: Settings, offline: None
) -> None:
    result = reno("demo", "--fake")
    assert result.code == 0, result.err
    assert "FAKE MODEL" in result.out
    db = _demo_db(settings)
    assert str(db) in result.out
    assert "Tier total" in result.out

    engine = make_engine(f"sqlite:///{db}")
    with make_session_factory(engine)() as s:
        unit = s.scalars(select(Unit)).one()
        assert unit.stage == "planned"
        issues = s.scalars(select(Issue).where(Issue.unit_id == unit.id)).all()
        lines = s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit.id)).all()
    engine.dispose()
    assert len(issues) >= 3
    assert {i.room for i in issues} >= {"Kitchen", "Bath 1"}
    assert len(lines) >= len(issues)
    assert any(line.primary_sku for line in lines)  # code picked real catalog items
    # The demo put the real build_model back (here: the test's raising stand-in).
    assert assessor_agent.build_model is _no_real_model
    assert planner_agent.build_model is _no_real_model

    # A second run starts from a fresh throwaway database.
    again = reno("demo", "--fake", "--json")
    assert again.code == 0, again.err
    data = json.loads(again.out)
    assert data["fake_model"] is True
    assert data["database"] == str(db)
    assert data["unit"]["stage"] == "planned"


def test_demo_without_key_exits_2_with_variable_name(reno: Reno, settings: Settings) -> None:
    result = reno("demo")
    assert result.code == 2
    assert "GOOGLE_API_KEY" in result.err
    assert "--fake" in result.err
    assert result.err.count("\n") == 1
    assert not _demo_db(settings).exists()


def test_demo_with_photos_uses_room_names(
    reno: Reno, settings: Settings, offline: None, tmp_path: Path, jpeg: Jpeg
) -> None:
    photos = tmp_path / "my-photos"
    (photos / "Bath 1").mkdir(parents=True)
    (photos / "kitchen.jpg").write_bytes(jpeg((120, 30, 30)))
    (photos / "Bath 1" / "IMG_0001.jpg").write_bytes(jpeg((30, 30, 120)))
    (photos / "readme.txt").write_text("not a photo")

    result = reno("demo", "--fake", "--photos", str(photos), "--json")
    assert result.code == 0, result.err
    data = json.loads(result.out)
    assert {m["room"] for m in data["media"]["stored"]} == {"Kitchen", "Bath 1"}
    assert [r["file"] for r in data["media"]["rejected"]] == [str(photos / "readme.txt")]
    assert {i["room"] for i in data["issues"]} == {"Kitchen", "Bath 1"}


def test_demo_photos_folder_must_exist(reno: Reno, tmp_path: Path) -> None:
    result = reno("demo", "--fake", "--photos", str(tmp_path / "nope"))
    assert result.code == 1
    assert result.err.count("\n") == 1 and "not a folder" in result.err


def test_demo_llm_answers_match_the_agent_schemas() -> None:
    llm = DemoLlm()
    assess = LlmRequest(
        contents=[
            types.Content(
                role="user",
                parts=[
                    types.Part(text="UNIT code=DEMO-101\nBatch 1 of 1."),
                    types.Part(text="MEDIA id=m-1 room=Kitchen kind=photo size=1600x1200"),
                    types.Part(text="MEDIA id=m-2 room=Bath 1 kind=video size=1280x720 t=4.0s"),
                ],
            )
        ]
    )
    answer = AssessorOutput.model_validate_json(_text(llm, assess))
    assert {(i.room, i.evidence[0].media_id) for i in answer.issues} == {
        ("Kitchen", "m-1"),
        ("Bath 1", "m-2"),
    }
    assert answer.issues[1].evidence[0].ts_s == 4.0

    plan = LlmRequest(
        contents=[
            types.Content(
                role="user",
                parts=[
                    types.Part(text="TIER RULES\nhigh: safety"),
                    types.Part(
                        text="SUBSTITUTION GROUPS (name | category | subcategory | coverage unit"
                        " | grades)\nGROUP PAINT-INT-WALL | Paint | Interior wall | sq_ft | good"
                    ),
                    types.Part(
                        text="LABOR TASKS (code | trade | unit | task)\n"
                        "TASK L-PNT-WALL | paint | sq_ft | Paint interior walls"
                    ),
                    types.Part(
                        text="ISSUES (id | room | category | severity | quantity | description)\n"
                        "ISSUE i-1 | Living | paint | moderate | 280 sq_ft | Scuffed walls\n"
                        "ISSUE i-2 | Other | hvac | major | unknown | Noisy unit"
                    ),
                ],
            )
        ]
    )
    lines = PlannerOutput.model_validate_json(_text(llm, plan)).lines
    assert [(ln.issue_id, ln.substitution_group, ln.task_code) for ln in lines] == [
        ("i-1", "PAINT-INT-WALL", "L-PNT-WALL"),
        ("i-2", None, None),
    ]
    assert lines[1].procurement_note


def _text(llm: DemoLlm, request: LlmRequest) -> str:
    async def first() -> str:
        async for response in llm.generate_content_async(request):
            assert response.content is not None and response.content.parts
            return response.content.parts[0].text or ""
        raise AssertionError("no response")

    return asyncio.run(first())


@pytest.mark.parametrize(
    ("models", "env", "missing"),
    [
        (["gemini-pro-latest"], {}, ["GOOGLE_API_KEY"]),
        (["gemini-pro-latest"], {"GEMINI_API_KEY": "x"}, []),
        (["gemini-pro-latest"], {"GOOGLE_GENAI_USE_VERTEXAI": "true"}, []),
        (["openai/some-model", "gemini-flash-latest"], {}, ["OPENAI_API_KEY", "GOOGLE_API_KEY"]),
        (["anthropic/some-model"], {"ANTHROPIC_API_KEY": "x"}, []),
        (["ollama/some-local-model"], {}, []),
        (["someprovider/model"], {}, []),  # unknown provider: LiteLLM reports it
    ],
)
def test_missing_key_vars(
    monkeypatch: pytest.MonkeyPatch, models: list[str], env: dict[str, str], missing: list[str]
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert missing_key_vars(models) == missing


# --- review findings (Task 7A re-check) ---------------------------------------------------------


def test_demo_refuses_a_folder_it_did_not_create(
    reno: Reno, settings: Settings, offline: None
) -> None:
    demo_dir = settings.resolve(DEMO_DIR)
    demo_dir.mkdir(parents=True)
    precious = demo_dir / "my-notes.txt"
    precious.write_text("keep me")
    result = reno("demo", "--fake")
    assert result.code == 1
    assert result.err.count("\n") == 1 and "not created by `reno demo`" in result.err
    assert precious.read_text() == "keep me"

    # An empty folder is fine, and a folder reno made (it has the marker) is replaced.
    precious.unlink()
    assert reno("demo", "--fake").code == 0
    assert reno("demo", "--fake").code == 0


def test_demo_refuses_when_real_data_lives_inside_the_demo_folder(
    reno: Reno, settings: Settings, offline: None
) -> None:
    settings.media_root = settings.resolve(DEMO_DIR) / "media"
    result = reno("demo", "--fake")
    assert result.code == 1 and "inside" in result.err
    assert not (settings.resolve(DEMO_DIR) / "demo.sqlite3").exists()


def test_demo_photos_inside_the_demo_folder_is_refused(
    reno: Reno, settings: Settings, offline: None
) -> None:
    inside = settings.resolve(DEMO_DIR) / "photos"
    result = reno("demo", "--fake", "--photos", str(inside))
    assert result.code == 1  # not a folder yet, so refused before anything is wiped
    inside.mkdir(parents=True)
    result = reno("demo", "--fake", "--photos", str(inside))
    assert result.code == 1 and "outside" in result.err


def test_demo_with_too_many_photos_is_refused_before_anything_is_wiped(
    reno: Reno, settings: Settings, offline: None, tmp_path: Path
) -> None:
    settings.max_items_per_upload = 2
    assert reno("demo", "--fake").code == 1  # five sample photos > 2
    photos = tmp_path / "many"
    photos.mkdir()
    for n in range(3):
        (photos / f"{n}.jpg").write_bytes(b"x")
    result = reno("demo", "--fake", "--photos", str(photos))
    assert result.code == 1 and "too many files" in result.err


def test_demo_restores_build_model_when_a_run_fails(
    reno: Reno, settings: Settings, offline: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("the planner failed")

    from reno_agents.cli import main as cli_main

    monkeypatch.setattr(cli_main, "run_planning", boom)
    result = reno("demo", "--fake")
    assert result.code == 1 and "the planner failed" in result.err
    assert assessor_agent.build_model is _no_real_model
    assert planner_agent.build_model is _no_real_model


def test_demo_replaces_a_folder_left_by_an_older_build(
    reno: Reno, settings: Settings, offline: None
) -> None:
    demo_dir = settings.resolve(DEMO_DIR)
    (demo_dir / "media").mkdir(parents=True)
    (demo_dir / "demo.sqlite3").write_bytes(b"old")
    (demo_dir / "demo.sqlite3-wal").write_bytes(b"old")
    (demo_dir / "photos").mkdir()
    assert reno("demo", "--fake").code == 0  # only files the demo itself makes: no marker needed


def test_demo_photos_folder_holding_the_demo_folder_skips_the_demo_files(
    reno: Reno, settings: Settings, offline: None, jpeg: Jpeg
) -> None:
    assert reno("demo", "--fake").code == 0  # leaves the previous run's files under base_dir
    (settings.base_dir / "mine").mkdir()
    (settings.base_dir / "mine" / "kitchen.jpg").write_bytes(jpeg((9, 99, 9)))
    result = reno("demo", "--fake", "--photos", str(settings.base_dir), "--json")
    assert result.code == 0, result.err
    data = json.loads(result.out)
    assert [Path(m["file"]).name for m in data["media"]["stored"]] == ["kitchen.jpg"]
    assert data["media"]["rejected"] == []
