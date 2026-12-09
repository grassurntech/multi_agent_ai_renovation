"""Assigning a unit's PM, field inspector and QA reviewer (design: unit-assignment)."""

from itertools import count

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.db.models import Activity, StageEvent, Unit, User
from reno_agents.domain.enums import Event, Stage
from reno_agents.domain.lifecycle import GuardFailed
from reno_agents.services.assignment import set_people
from reno_agents.services.qa_review import barred_reviewers

_seq = count(1)


def _user(s: Session, *roles: str, active: bool = True) -> User:
    n = next(_seq)
    user = User(email=f"p{n}@example.com", display_name=f"P {n}", roles=list(roles), active=active)
    s.add(user)
    s.flush()
    return user


def _unit(s: Session, stage: str = "draft", **people: str | None) -> Unit:
    unit = Unit(code=f"U-AS-{next(_seq)}", label="Assign", stage=stage, **people)
    s.add(unit)
    s.flush()
    return unit


def _logged(s: Session, unit: Unit) -> list[tuple[str, str | None, str | None]]:
    rows = s.scalars(select(Activity).where(Activity.unit_id == unit.id).order_by(Activity.at))
    return sorted(
        (a.detail["slot"], a.detail["from_id"], a.detail["to_id"])
        for a in rows
        if a.action == "people_changed"
    )


def _people(unit: Unit) -> tuple[str | None, str | None, str | None]:
    return unit.pm_user_id, unit.inspector_user_id, unit.qa_user_id


def test_admin_sets_all_three_and_each_is_logged(session: Session) -> None:
    admin, unit = _user(session, "admin"), _unit(session)
    pm, ins, qa = (
        _user(session, "pm"),
        _user(session, "field_inspector"),
        _user(session, "qa_reviewer"),
    )
    changed = set_people(
        session,
        unit.id,
        actor_id=admin.id,
        changes={"pm": (None, pm.id), "inspector": (None, ins.id), "qa": (None, qa.id)},
    )
    assert changed == ["pm", "inspector", "qa"]
    assert _people(unit) == (pm.id, ins.id, qa.id)
    assert _logged(session, unit) == [
        ("inspector", None, ins.id),
        ("pm", None, pm.id),
        ("qa", None, qa.id),
    ]


def test_unit_pm_may_set_the_inspector_only(session: Session) -> None:
    pm, ins = _user(session, "pm"), _user(session, "field_inspector")
    unit = _unit(session, pm_user_id=pm.id)
    assert set_people(session, unit.id, actor_id=pm.id, changes={"inspector": (None, ins.id)}) == [
        "inspector"
    ]
    for changes in (
        {"qa": (None, _user(session, "qa_reviewer").id)},
        {"pm": (pm.id, None)},
        {"inspector": (ins.id, None), "qa": (None, None)},
    ):
        with pytest.raises(PermissionError):
            set_people(session, unit.id, actor_id=pm.id, changes=changes)
    assert _people(unit) == (pm.id, ins.id, None)


@pytest.mark.parametrize("roles", [("pm",), ("field_inspector",), ("asset_manager",), ()])
def test_nobody_else_may_assign(session: Session, roles: tuple[str, ...]) -> None:
    unit = _unit(session, pm_user_id=_user(session, "pm").id)
    outsider = _user(session, *roles)
    ins = _user(session, "field_inspector")
    with pytest.raises(PermissionError):
        set_people(session, unit.id, actor_id=outsider.id, changes={"inspector": (None, ins.id)})
    assert unit.inspector_user_id is None


def test_a_deactivated_admin_cannot_assign(session: Session) -> None:
    admin, unit = _user(session, "admin", active=False), _unit(session)
    with pytest.raises(PermissionError):
        set_people(session, unit.id, actor_id=admin.id, changes={"pm": (None, None)})


def test_admin_who_is_the_pm_may_pick_the_reviewer_but_not_themselves(session: Session) -> None:
    boss = _user(session, "admin", "pm", "qa_reviewer")
    unit = _unit(session, pm_user_id=boss.id)
    with pytest.raises(ValueError, match="cannot review"):
        set_people(session, unit.id, actor_id=boss.id, changes={"qa": (None, boss.id)})
    other = _user(session, "qa_reviewer")
    assert set_people(session, unit.id, actor_id=boss.id, changes={"qa": (None, other.id)}) == [
        "qa"
    ]


def test_a_former_pm_cannot_become_the_reviewer(session: Session) -> None:
    admin = _user(session, "admin")
    first = _user(session, "pm", "qa_reviewer")
    second = _user(session, "pm")
    unit = _unit(session, pm_user_id=first.id)
    set_people(session, unit.id, actor_id=admin.id, changes={"pm": (first.id, second.id)})
    assert barred_reviewers(session, unit) == {first.id, second.id}
    with pytest.raises(ValueError, match="cannot review"):
        set_people(session, unit.id, actor_id=admin.id, changes={"qa": (None, first.id)})
    assert unit.qa_user_id is None


def test_someone_who_acted_as_pm_cannot_become_the_reviewer(session: Session) -> None:
    admin, actor = _user(session, "admin"), _user(session, "pm", "qa_reviewer")
    unit = _unit(session)
    session.add(
        StageEvent(
            unit_id=unit.id,
            from_stage=Stage.PLANNED,
            to_stage=Stage.AWAITING_AM_APPROVAL,
            event=Event.SCOPE_SUBMITTED,
            actor_user_id=actor.id,
        )
    )
    session.flush()
    with pytest.raises(ValueError, match="cannot review"):
        set_people(session, unit.id, actor_id=admin.id, changes={"qa": (None, actor.id)})


def test_the_reviewer_cannot_be_made_pm(session: Session) -> None:
    admin, both = _user(session, "admin"), _user(session, "pm", "qa_reviewer")
    unit = _unit(session, qa_user_id=both.id)
    with pytest.raises(ValueError, match="cannot review"):
        set_people(session, unit.id, actor_id=admin.id, changes={"pm": (None, both.id)})
    # Taking them out of the reviewer slot in the same save is fine.
    assert set_people(
        session, unit.id, actor_id=admin.id, changes={"pm": (None, both.id), "qa": (both.id, None)}
    ) == ["pm", "qa"]
    assert _people(unit) == (both.id, None, None)


def test_one_save_cannot_make_the_same_person_pm_and_reviewer(session: Session) -> None:
    admin, both = _user(session, "admin"), _user(session, "pm", "qa_reviewer")
    unit = _unit(session)
    with pytest.raises(ValueError, match="cannot review"):
        set_people(
            session,
            unit.id,
            actor_id=admin.id,
            changes={"pm": (None, both.id), "qa": (None, both.id)},
        )
    assert _people(unit) == (None, None, None)


def test_stale_expected_value_changes_nothing(session: Session) -> None:
    admin, unit = _user(session, "admin"), _unit(session)
    now = _user(session, "field_inspector")
    unit.inspector_user_id = now.id
    session.flush()
    with pytest.raises(GuardFailed, match="Reload"):
        set_people(
            session,
            unit.id,
            actor_id=admin.id,
            changes={
                "pm": (None, _user(session, "pm").id),
                "inspector": (None, _user(session, "field_inspector").id),
            },
        )
    assert _people(unit) == (None, now.id, None)
    assert _logged(session, unit) == []


@pytest.mark.parametrize(
    ("roles", "active"), [(("pm",), True), (("field_inspector",), False), ((), True)]
)
def test_inactive_or_wrong_role_is_refused(
    session: Session, roles: tuple[str, ...], active: bool
) -> None:
    admin, unit = _user(session, "admin"), _unit(session)
    bad = _user(session, *roles, active=active)
    for new in (bad.id, "no-such-user"):
        with pytest.raises(ValueError, match="active user"):
            set_people(session, unit.id, actor_id=admin.id, changes={"inspector": (None, new)})
    assert unit.inspector_user_id is None


def test_a_person_who_no_longer_counts_may_stay_or_be_replaced(session: Session) -> None:
    admin = _user(session, "admin")
    gone = _user(session, "field_inspector", active=False)
    unit = _unit(session, inspector_user_id=gone.id)
    assert (
        set_people(session, unit.id, actor_id=admin.id, changes={"inspector": (gone.id, gone.id)})
        == []
    )
    assert set_people(
        session, unit.id, actor_id=admin.id, changes={"inspector": (gone.id, None)}
    ) == ["inspector"]


def test_clearing_a_slot_and_a_no_op_save(session: Session) -> None:
    admin, pm = _user(session, "admin"), _user(session, "pm")
    unit = _unit(session, pm_user_id=pm.id)
    assert set_people(session, unit.id, actor_id=admin.id, changes={"pm": (pm.id, pm.id)}) == []
    assert _logged(session, unit) == []
    assert set_people(session, unit.id, actor_id=admin.id, changes={"pm": (pm.id, None)}) == ["pm"]
    assert unit.pm_user_id is None


@pytest.mark.parametrize("stage", list(Stage))
def test_assignment_works_in_every_stage(session: Session, stage: Stage) -> None:
    admin, qa = _user(session, "admin"), _user(session, "qa_reviewer")
    unit = _unit(session, stage=stage.value)
    assert set_people(session, unit.id, actor_id=admin.id, changes={"qa": (None, qa.id)}) == ["qa"]
    assert unit.stage == stage.value


def test_unknown_unit_and_unknown_slot(session: Session) -> None:
    admin = _user(session, "admin")
    with pytest.raises(LookupError):
        set_people(session, "no-such-unit", actor_id=admin.id, changes={"qa": (None, None)})
    with pytest.raises(ValueError):
        set_people(session, _unit(session).id, actor_id=admin.id, changes={"boss": (None, None)})  # type: ignore[dict-item]
