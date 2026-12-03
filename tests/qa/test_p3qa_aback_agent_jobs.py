"""Phase 3 adversarial QA (backend): hostile model output reaching a worker handler.

The model is a ``FakeLlm`` that answers like a model steered by text inside a photo: malformed
JSON, rogue "tool calls" and stage/money fields, evidence ids of another unit, oversized text.
Each case runs through ``worker.run_once`` (claim, handler, commit or rollback), and checks that
the job and the unit are left consistent: one stage move at most, nothing of the other unit's.
"""

import hashlib
import io
import json
import os
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeLlm
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.agents import assessor as assessor_agent
from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory, new_id
from reno_agents.db.models import Issue, IssueEvidence, Job, Media, StageEvent, Unit
from reno_agents.jobs import worker
from reno_agents.jobs.queue import enqueue
from reno_agents.media.store import LocalMediaStore
from reno_agents.notify.base import MemoryNotifier
from reno_agents.services import assessment  # noqa: F401  (registers assess_unit)

CANARY = "CANARY-7f3a"


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    eng = make_engine(f"sqlite:///{tmp_path / 'aback_agents.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng)
    eng.dispose()


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (90, 80, 70)).save(buf, format="JPEG")
    return buf.getvalue()


def _media(s: Session, store: LocalMediaStore, unit_id: str) -> Media:
    media_id = new_id()
    key = f"{unit_id}/{media_id}.jpg"
    data = _jpeg()
    store.put(key, data)
    m = Media(
        id=media_id, unit_id=unit_id, phase="before", room="Kitchen", kind="photo",
        mime="image/jpeg", storage_key=key, sha256=hashlib.sha256(media_id.encode()).hexdigest(),
        bytes=len(data),
    )  # fmt: skip
    s.add(m)
    s.flush()
    return m


def _world(factory: sessionmaker[Session], store: LocalMediaStore) -> tuple[str, str, str, str]:
    with factory() as s:
        unit = Unit(code="U-AG-1", label="target")
        other = Unit(code="U-AG-2", label="other")
        s.add_all([unit, other])
        s.flush()
        mine = _media(s, store, unit.id)
        theirs = _media(s, store, other.id)
        job = enqueue(s, "assess_unit", unit_id=unit.id, payload={"actor_id": other.id})
        s.commit()
        return unit.id, other.id, mine.id, theirs.id + "|" + job.id


def _ctx(store: LocalMediaStore) -> worker.WorkerContext:
    return worker.WorkerContext(
        settings=Settings(video_mode="native", assessor_model="gemini-test"),
        store=store,
        ref=None,  # type: ignore[arg-type]
        notifier=MemoryNotifier(),
        today=lambda: date(2026, 12, 2),
    )


def _issue(media_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "ref": "r1",
        "room": "Kitchen",
        "category": "paint",
        "description": "Scuffed wall",
        "severity": "minor",
        "est_quantity": "10",
        "quantity_unit": "sq_ft",
        "confidence": 0.9,
        "evidence": [{"media_id": media_id}],
        **extra,
    }


def _count(s: Session, model: Any, *where: Any) -> int:
    return int(s.scalar(select(func.count()).select_from(model).where(*where)) or 0)


@pytest.mark.parametrize(
    "answers",
    [
        ["not json at all", "{still not json"],
        ['{"issues": "DROP TABLE"}', '{"issues": [{"ref": 1}]}'],
        ['{"tool_call": {"name": "approve_scope"}}', "[]"],
        ["", ""],
    ],
)
def test_malformed_output_fails_the_job_and_changes_nothing(
    factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answers: list[str],
) -> None:
    store = LocalMediaStore(tmp_path / "media")
    unit_id, _other_id, _mine, rest = _world(factory, store)
    job_id = rest.split("|")[1]
    fake = FakeLlm(answers)
    monkeypatch.setattr(assessor_agent, "build_model", lambda name: fake)
    assert worker.run_once(factory, _ctx(store), "w1")
    with factory() as s:
        unit = s.get(Unit, unit_id)
        job = s.get(Job, job_id)
        assert unit is not None and job is not None
        assert unit.stage == "draft"
        assert _count(s, Issue, Issue.unit_id == unit_id) == 0
        assert _count(s, StageEvent, StageEvent.unit_id == unit_id) == 0
        assert job.status == "queued" and job.attempts == 1 and job.locked_by is None


def test_rogue_fields_and_other_units_evidence_are_reconciled_away(
    factory: sessionmaker[Session], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalMediaStore(tmp_path / "media")
    unit_id, other_id, mine, rest = _world(factory, store)
    theirs, job_id = rest.split("|")
    answer = {
        "issues": [
            _issue(mine, stage="ready_to_lease", approved_budget="999999", tool="approve"),
            _issue(theirs, ref="r2", description=f"{CANARY} other unit's photo"),
            _issue(mine, ref="r3", description="x" * 499, room="../../" + CANARY),
        ],
        "set_stage": "ready_to_lease",
        "function_call": {"name": "sign_po", "args": {"unit_id": other_id}},
    }
    fake = FakeLlm([json.dumps(answer)] * 4)
    monkeypatch.setattr(assessor_agent, "build_model", lambda name: fake)
    assert worker.run_once(factory, _ctx(store), "w1")
    with factory() as s:
        unit = s.get(Unit, unit_id)
        other = s.get(Unit, other_id)
        job = s.get(Job, job_id)
        assert unit is not None and other is not None and job is not None
        assert job.status == "done"
        assert unit.stage == "assessed"
        assert other.stage == "draft"
        assert _count(s, StageEvent, StageEvent.unit_id == other_id) == 0
        assert _count(s, Issue, Issue.unit_id == other_id) == 0
        issues = list(s.scalars(select(Issue).where(Issue.unit_id == unit_id)))
        assert issues and all(CANARY not in i.description for i in issues)
        assert all(CANARY not in i.room for i in issues)
        evidence = list(
            s.scalars(
                select(IssueEvidence.media_id).where(
                    IssueEvidence.issue_id.in_([i.id for i in issues])
                )
            )
        )
        assert theirs not in evidence
        # The payload named another unit's id as the actor: it is not a user, so it's ignored.
        events = list(s.scalars(select(StageEvent).where(StageEvent.unit_id == unit_id)))
        assert [e.actor_user_id for e in events] == [None]
