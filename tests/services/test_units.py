from decimal import Decimal

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import ORMExecuteState, Session

from reno_agents.db.models import StageEvent, Unit, User
from reno_agents.domain.enums import Event, Stage
from reno_agents.domain.lifecycle import GuardFailed, InvalidTransition, TransitionContext
from reno_agents.services.units import apply_event, create_unit


def _events(s: Session, unit_id: str) -> list[StageEvent]:
    rows = s.scalars(select(StageEvent).where(StageEvent.unit_id == unit_id)).all()
    return sorted(rows, key=lambda r: r.at)


def _event_count(s: Session) -> int:
    return s.scalar(select(func.count()).select_from(StageEvent)) or 0


@pytest.fixture
def pm(session: Session) -> User:
    u = User(email="pm@example.com", display_name="Test PM", roles=["pm"])
    session.add(u)
    session.flush()
    return u


def test_create_unit_starts_in_draft(session: Session) -> None:
    u = create_unit(session, code="U-100", label="Unit 100")
    assert u.id
    assert u.stage == Stage.DRAFT
    stored = session.scalars(select(Unit).where(Unit.code == "U-100")).one()
    assert stored.id == u.id
    assert stored.label == "Unit 100"
    assert stored.pm_user_id is None
    assert _event_count(session) == 0


def test_create_unit_records_the_pm(session: Session, pm: User) -> None:
    u = create_unit(session, code="U-101", label="Unit 101", pm_user_id=pm.id)
    assert u.pm_user_id == pm.id


def test_create_unit_rejects_a_duplicate_code(session: Session) -> None:
    create_unit(session, code="U-102", label="first")
    with pytest.raises(IntegrityError):
        create_unit(session, code="U-102", label="second")


def test_assessor_run_moves_draft_to_assessed_with_audit(session: Session, pm: User) -> None:
    u = create_unit(session, code="U-200", label="Unit 200")

    new = apply_event(session, u.id, Event.ASSESSOR_RUN, actor_id=pm.id, note="first pass")

    assert new is Stage.ASSESSED
    assert session.get(Unit, u.id).stage == Stage.ASSESSED  # type: ignore[union-attr]
    (row,) = _events(session, u.id)
    assert row.event == "assessor_run"
    assert row.from_stage == "draft"
    assert row.to_stage == "assessed"
    assert row.actor_user_id == pm.id
    assert row.note == "first pass"
    session.expire_all()  # read the stored timestamp back, not the Python default
    assert _events(session, u.id)[0].at.tzinfo is not None


def test_system_actor_is_allowed(session: Session) -> None:
    u = create_unit(session, code="U-201", label="Unit 201")
    apply_event(session, u.id, Event.ASSESSOR_RUN, actor_id=None)
    (row,) = _events(session, u.id)
    assert row.actor_user_id is None
    assert row.note is None


def test_invalid_event_raises_and_writes_nothing(session: Session) -> None:
    u = create_unit(session, code="U-300", label="Unit 300")
    session.commit()

    with pytest.raises(InvalidTransition):
        apply_event(session, u.id, Event.QA_PASSED, actor_id=None)

    assert session.get(Unit, u.id).stage == Stage.DRAFT  # type: ignore[union-attr]
    assert _event_count(session) == 0
    session.rollback()
    session.expire_all()
    assert session.get(Unit, u.id).stage == Stage.DRAFT  # type: ignore[union-attr]
    assert _event_count(session) == 0


def test_failed_guard_raises_and_writes_nothing(session: Session) -> None:
    u = create_unit(session, code="U-301", label="Unit 301")
    apply_event(session, u.id, Event.ASSESSOR_RUN, actor_id=None)
    apply_event(session, u.id, Event.PLANNER_RUN, actor_id=None)
    before = _event_count(session)

    with pytest.raises(GuardFailed):
        apply_event(session, u.id, Event.SCOPE_SUBMITTED, actor_id=None)

    assert session.get(Unit, u.id).stage == Stage.PLANNED  # type: ignore[union-attr]
    assert _event_count(session) == before


def test_guarded_event_uses_the_context(session: Session) -> None:
    u = create_unit(session, code="U-302", label="Unit 302")
    apply_event(session, u.id, Event.ASSESSOR_RUN, actor_id=None)
    apply_event(session, u.id, Event.PLANNER_RUN, actor_id=None)
    ctx = TransitionContext(scope_total=Decimal("15000.01"), approval_threshold=Decimal("15000"))

    new = apply_event(session, u.id, Event.SCOPE_SUBMITTED, actor_id=None, ctx=ctx)

    assert new is Stage.AWAITING_AM_APPROVAL
    last = _events(session, u.id)[-1]
    assert (last.event, last.from_stage, last.to_stage) == (
        "scope_submitted",
        "planned",
        "awaiting_am_approval",
    )


def test_audit_trail_follows_each_event(session: Session) -> None:
    u = create_unit(session, code="U-400", label="Unit 400")
    apply_event(session, u.id, Event.ASSESSOR_RUN, actor_id=None)
    apply_event(session, u.id, Event.ASSESSOR_RUN, actor_id=None)  # re-run stays assessed
    apply_event(session, u.id, Event.PLANNER_RUN, actor_id=None)

    trail = [(r.from_stage, r.to_stage) for r in _events(session, u.id)]
    assert trail == [("draft", "assessed"), ("assessed", "assessed"), ("assessed", "planned")]


def test_reads_the_current_stage_from_the_database(session: Session) -> None:
    # The session already holds this unit as 'draft'; another writer moved it on.
    u = create_unit(session, code="U-500", label="Unit 500")
    session.commit()
    session.execute(text("UPDATE units SET stage = 'assessed' WHERE id = :id"), {"id": u.id})

    new = apply_event(session, u.id, Event.PLANNER_RUN, actor_id=None)

    assert new is Stage.PLANNED
    (row,) = _events(session, u.id)
    assert row.from_stage == "assessed"


def test_events_only_touch_their_own_unit(session: Session) -> None:
    a = create_unit(session, code="U-600", label="A")
    b = create_unit(session, code="U-601", label="B")
    apply_event(session, a.id, Event.ASSESSOR_RUN, actor_id=None)
    assert session.get(Unit, b.id).stage == Stage.DRAFT  # type: ignore[union-attr]
    assert _events(session, b.id) == []


def test_the_unit_row_is_locked(session: Session) -> None:
    # SQLite ignores FOR UPDATE, so check the statement as PostgreSQL would run it.
    u = create_unit(session, code="U-700", label="Unit 700")
    seen: list[str] = []

    def capture(state: ORMExecuteState) -> None:
        if state.is_select:
            seen.append(str(state.statement.compile(dialect=postgresql.dialect())))

    event.listen(session, "do_orm_execute", capture)
    try:
        apply_event(session, u.id, Event.ASSESSOR_RUN, actor_id=None)
    finally:
        event.remove(session, "do_orm_execute", capture)

    unit_selects = [sql for sql in seen if "FROM units" in sql]
    assert unit_selects
    assert all(sql.rstrip().endswith("FOR UPDATE") for sql in unit_selects)


def test_unknown_unit_raises_lookup_error(session: Session) -> None:
    with pytest.raises(LookupError):
        apply_event(session, "no-such-unit", Event.ASSESSOR_RUN, actor_id=None)
    assert _event_count(session) == 0
