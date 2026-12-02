"""P3 re-check, core: the cost limits at, just under and just over the limit, in the entry points
that are not the web (service, CLI, worker), and whether a limit can leave a unit stuck.
"""

import io
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from p3rc_fcore_support import REPO, TODAY, RcLlm, clean_env, install_llm, make_settings, tint
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.agents.planner import PLANNER_MAX_CHARS, planner_message
from reno_agents.cli.main import main as reno_main
from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Issue, Job, Media, Unit, User
from reno_agents.domain.enums import Event, Severity
from reno_agents.domain.errors import RunTooLarge
from reno_agents.jobs import worker
from reno_agents.jobs.queue import enqueue
from reno_agents.media.intake import ingest_many
from reno_agents.media.store import LocalMediaStore
from reno_agents.notify.base import MemoryNotifier
from reno_agents.reference import load_reference
from reno_agents.services import assessment
from reno_agents.services.assessment import (
    MAX_ISSUES_PER_UNIT,
    add_issue,
)
from reno_agents.services.reference_admin import active_reference, upload_reference
from reno_agents.services.units import apply_event, create_unit


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    clean_env(monkeypatch)


def _unit(s: Session) -> Unit:
    return create_unit(s, code="LIM-1", label="l")


def _put(s: Session, store: LocalMediaStore, unit: Unit, settings: Settings, phase: str,
         n: int, start: int = 0, room: str = "Kitchen"):  # type: ignore[no-untyped-def]  # fmt: skip
    return ingest_many(
        s, store, unit_id=unit.id,
        files=[(f"{phase}{i}.jpg", tint(start + i), room) for i in range(n)],
        phase=phase, uploader_id=None, settings=settings,
    )  # fmt: skip


# --- media per unit and phase -------------------------------------------------------------------


@pytest.mark.parametrize(("cap", "files", "stored"), [(5, 4, 4), (5, 5, 5), (5, 6, 5), (1, 2, 1)])
def test_media_cap_just_under_at_and_over(
    session: Session, tmp_path: Path, cap: int, files: int, stored: int
) -> None:
    settings = make_settings(tmp_path, max_media_per_unit_phase=cap, max_batches_per_run=100)
    store = LocalMediaStore(settings.media_root)
    unit = _unit(session)
    got = _put(session, store, unit, settings, "before", files)
    assert len(got.stored) == stored
    assert len(got.rejected) == files - stored
    # a re-sent file is never "new": at the cap it is a duplicate, not a refusal
    held = len(list(session.scalars(select(Media).where(Media.unit_id == unit.id))))
    again = _put(session, store, unit, settings, "before", 1)
    assert not again.rejected
    assert len(list(session.scalars(select(Media).where(Media.unit_id == unit.id)))) == held
    # another phase counts on its own, "progress" included
    other = _put(session, store, unit, settings, "progress", 1, start=500)
    assert len(other.stored) == 1


def test_a_cap_refusal_names_the_limit_and_stores_nothing_for_that_file(
    session: Session, tmp_path: Path
) -> None:
    settings = make_settings(tmp_path, max_media_per_unit_phase=1)
    store = LocalMediaStore(settings.media_root)
    unit = _unit(session)
    got = _put(session, store, unit, settings, "before", 2)
    [(name, reason)] = got.rejected
    assert name == "before1.jpg" and "1" in reason
    keys = {p.name for p in settings.media_root.rglob("*") if p.is_file()}
    assert len(keys) == 1  # no orphan file for the refused one


# --- the reno CLI ---------------------------------------------------------------------------------


@dataclass
class Out:
    code: int
    out: str
    err: str


@pytest.fixture
def cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> Callable[..., tuple[Callable[..., Out], Settings]]:
    def make(**kw: object) -> tuple[Callable[..., Out], Settings]:
        settings = make_settings(tmp_path, **kw)

        def run(*argv: str) -> Out:
            capsys.readouterr()
            code = reno_main(list(argv), settings=settings)
            got = capsys.readouterr()
            return Out(code, got.out, got.err)

        assert run("init").code == 0
        return run, settings

    return make


def _jpg(path: Path, i: int) -> Path:
    path.write_bytes(tint(i))
    return path


def test_cli_media_add_at_the_cap_and_over(
    cli: Callable[..., tuple[Callable[..., Out], Settings]], tmp_path: Path
) -> None:
    run, _settings = cli(max_media_per_unit_phase=3)
    assert run("unit", "create", "C-1", "--label", "c").code == 0
    files = [str(_jpg(tmp_path / f"p{i}.jpg", i)) for i in range(5)]
    got = run("media", "add", "C-1", *files, "--phase", "before", "--room", "Kitchen", "--json")
    data = json.loads(got.out)
    assert len(data["stored"]) == 3 and len(data["rejected"]) == 2, data
    assert "Traceback" not in got.err


def test_cli_assess_over_the_batch_limit_exits_1_with_one_line_and_changes_nothing(
    cli: Callable[..., tuple[Callable[..., Out], Settings]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "dummy-test-key")
    llm = RcLlm()
    install_llm(monkeypatch, llm)
    run, settings = cli(batch_max_items=1, max_batches_per_run=100)
    assert run("unit", "create", "C-2", "--label", "c").code == 0
    for i in range(3):
        _jpg(tmp_path / f"q{i}.jpg", 20 + i)
        assert run("media", "add", "C-2", str(tmp_path / f"q{i}.jpg"), "--phase", "before",
                   "--room", "Kitchen").code == 0  # fmt: skip
    # now lower the limit under what the unit holds (a config change, or a race past the soft check)
    low = settings.model_copy(update={"max_batches_per_run": 2})
    code = reno_main(["assess", "C-2"], settings=low)
    assert code == 1
    assert llm.calls == []  # no model call
    ok = reno_main(
        ["assess", "C-2"], settings=settings.model_copy(update={"max_batches_per_run": 3})
    )
    assert ok == 0


def test_cli_with_a_batch_limit_of_exactly_the_need_runs(
    cli: Callable[..., tuple[Callable[..., Out], Settings]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "dummy-test-key")
    install_llm(monkeypatch, RcLlm())
    run, _settings = cli(batch_max_items=2, max_batches_per_run=2)
    run("unit", "create", "C-3", "--label", "c")
    for i in range(4):
        _jpg(tmp_path / f"r{i}.jpg", 40 + i)
    got = run("media", "add", "C-3", *[str(tmp_path / f"r{i}.jpg") for i in range(5 - 1)],
              "--phase", "before", "--room", "Kitchen", "--json")  # fmt: skip
    assert len(json.loads(got.out)["stored"]) == 4
    _jpg(tmp_path / "r4.jpg", 99)
    over = run("media", "add", "C-3", str(tmp_path / "r4.jpg"), "--phase", "before",
               "--room", "Kitchen", "--json")  # fmt: skip
    assert len(json.loads(over.out)["rejected"]) == 1  # a 5th file would need a 3rd batch
    assert run("assess", "C-3").code == 0


# --- the worker -----------------------------------------------------------------------------------


@pytest.fixture
def factory(tmp_path: Path):  # type: ignore[no-untyped-def]
    eng = make_engine(f"sqlite:///{tmp_path / 'lim.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng, lazy=True)
    eng.dispose()


def test_a_worker_job_over_the_batch_limit_fails_once_and_the_unit_stays_runnable(
    factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,  # type: ignore[no-untyped-def]
) -> None:
    settings = make_settings(
        tmp_path, batch_max_items=1, max_batches_per_run=2, max_media_per_unit_phase=50
    )
    llm = RcLlm()
    install_llm(monkeypatch, llm)
    store = LocalMediaStore(settings.media_root)
    with factory() as s:
        unit = _unit(s)
        for i in range(3):  # three photos, one per batch: over the limit of two
            s.add(Media(unit_id=unit.id, kind="photo", phase="before", room="Kitchen",
                        sha256=f"{i:064d}", storage_key=f"{unit.id}/{i}.jpg", mime="image/jpeg",
                        bytes=10))  # fmt: skip
            (settings.media_root / unit.id).mkdir(parents=True, exist_ok=True)
            (settings.media_root / unit.id / f"{i}.jpg").write_bytes(tint(i))
        s.flush()
        job = enqueue(s, "assess_unit", unit_id=unit.id)
        s.commit()
        job_id, unit_id = job.id, unit.id
    worker.load_handlers()
    ctx = worker.WorkerContext(
        settings=settings, store=store, ref=load_reference(settings), notifier=MemoryNotifier(),
        today=lambda: date(2026, 12, 2),
    )  # fmt: skip
    assert worker.run_once(factory, ctx, "w") is True
    with factory() as s:
        job = s.get(Job, job_id)
        assert job is not None
        assert (job.status, job.attempts) == ("failed", 1), (job.status, job.attempts, job.error)
        assert "RunTooLarge" in (job.error or "") and "MAX_BATCHES" in (job.error or "")
        assert s.get(Unit, unit_id).stage == "draft"  # type: ignore[union-attr]
        assert list(s.scalars(select(Issue))) == []
    assert llm.calls == []
    # With room for a third batch the same unit assesses fine: nothing was left half done.
    ctx2 = worker.WorkerContext(
        settings=settings.model_copy(update={"max_batches_per_run": 3}), store=store,
        ref=ctx.ref, notifier=MemoryNotifier(), today=ctx.today,
    )  # fmt: skip
    with factory() as s:
        enqueue(s, "assess_unit", unit_id=unit_id)
        s.commit()
    assert worker.run_once(factory, ctx2, "w") is True
    with factory() as s:
        assert s.get(Unit, unit_id).stage == "assessed"  # type: ignore[union-attr]


# --- issues per unit ------------------------------------------------------------------------------


def _manual(s: Session, unit_id: str, actor: str, n: int) -> Issue:
    return add_issue(
        s, unit_id, actor_id=actor, room="Kitchen", category="paint", description=f"issue {n}",
        severity=Severity.MINOR, confirmed_quantity=None, quantity_unit=None, evidence=[],
    )  # fmt: skip


def test_manual_issues_stop_at_the_limit_and_a_removal_frees_a_slot(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(assessment, "MAX_ISSUES_PER_UNIT", 4)
    monkeypatch.setattr(assessment, "MAX_ISSUE_ROWS_PER_UNIT", 6)
    pm = User(email="pm@example.com", display_name="PM", roles=["pm"])
    session.add(pm)
    session.flush()
    unit = create_unit(session, code="LIM-2", label="l", pm_user_id=pm.id)
    apply_event(session, unit.id, Event.ASSESSOR_RUN, actor_id=None)
    made = [_manual(session, unit.id, pm.id, n) for n in range(4)]  # just under, then at
    with pytest.raises(RunTooLarge):
        _manual(session, unit.id, pm.id, 4)  # over
    assessment.remove_issue(session, made[0].id, actor_id=pm.id)
    _manual(session, unit.id, pm.id, 5)  # a slot is free again
    assessment.remove_issue(session, made[1].id, actor_id=pm.id)
    # live 3 (<4), rows 5 (<6): one more fits; then the rows limit (live 4, rows 6) refuses
    _manual(session, unit.id, pm.id, 6)
    with pytest.raises(RunTooLarge):
        _manual(session, unit.id, pm.id, 7)


# --- the planner request --------------------------------------------------------------------------


def _inventory_csv(groups: int) -> str:
    head = ("sku,category,subcategory,item_name,brand,model,spec,unit,unit_cost,currency,supplier,"
            "lead_time_days,grade,substitution_group,coverage_per_unit,coverage_unit,waste_pct,"
            "approved,approved_until")  # fmt: skip
    rows = [head]
    for i in range(groups):
        rows.append(
            f"SKU-{i:05d},Paint,Interior wall,Wall paint {i},Brand,M{i},Spec {i},gallon,28.00,USD,"
            f"Acme,2,good,GROUP-NUMBER-{i:05d}-OF-THE-LONG-CATALOG,350,sq_ft,10,Y,2027-12-31"
        )
    return "\n".join(rows) + "\n"


@pytest.mark.xfail(
    strict=True,
    reason="P3RC-FCORE-3: a valid, activated inventory upload (2,600 groups, 0.5 MB, well inside "
    "the loader's 20,000-row limit) makes every planner request exceed PLANNER_MAX_CHARS, so "
    "every plan_unit job fails for good (RunTooLarge, no retry) until an admin reverts",
)
def test_a_valid_reference_upload_must_not_make_planning_impossible_for_every_unit(
    session: Session, tmp_path: Path
) -> None:
    settings = make_settings(tmp_path)
    admin = User(email="admin@example.com", display_name="A", roles=["admin"])
    session.add(admin)
    session.flush()
    result = upload_reference(
        session, "inventory", _inventory_csv(2600), actor_id=admin.id, settings=settings
    )
    assert not result.errors, result.errors[:2]  # the upload is accepted and active
    ref = active_reference(session, settings, base=load_reference(settings))
    unit = _unit(session)
    issue = Issue(unit_id=unit.id, room="Kitchen", category="paint", description="one issue",
                  severity="minor", confidence=0.9, source="manual")  # fmt: skip
    session.add(issue)
    session.flush()
    try:
        parts = planner_message([issue], ref, date(2026, 12, 2))
    except RunTooLarge as exc:
        pytest.fail(f"a one-issue unit cannot be planned after an accepted upload: {exc}")
    assert sum(len(p.text or "") for p in parts) <= PLANNER_MAX_CHARS


def test_planner_request_with_a_full_set_of_long_issues_fits_with_the_sample_reference(
    session: Session, tmp_path: Path
) -> None:
    ref = load_reference(make_settings(tmp_path))
    unit = _unit(session)
    issues = [
        Issue(unit_id=unit.id, room="Bedroom 1", category="paint", description="x" * 500,
              severity="minor", confidence=0.9, source="manual")
        for _ in range(MAX_ISSUES_PER_UNIT)
    ]  # fmt: skip
    session.add_all(issues)
    session.flush()
    parts = planner_message(issues, ref, date(2026, 12, 2))
    assert sum(len(p.text or "") for p in parts) < PLANNER_MAX_CHARS
    assert Decimal("1") == Decimal("1") and REPO.exists() and TODAY and Config and command
    assert io and os and Image
