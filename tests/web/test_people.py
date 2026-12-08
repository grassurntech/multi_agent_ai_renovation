"""The People box on the unit page: who is offered which list, and what saving it does."""

import re
from collections.abc import Callable

import pytest
from assign_support import put
from conftest import csrf
from fastapi.testclient import TestClient
from seed_units import add_unit
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import Activity, Unit, User
from reno_agents.services.activity import PEOPLE_CHANGED

MakeUser = Callable[..., User]
LoginAs = Callable[..., User]
Factory = sessionmaker[Session]
Slots = tuple[str | None, str | None, str | None]


@pytest.fixture
def unit_id(factory: Factory) -> str:
    return add_unit(factory, "PPL-1")


def _box(client: TestClient, unit_id: str) -> str:
    page = client.get(f"/units/{unit_id}")
    assert page.status_code == 200
    found = re.search(r'<section class="card people".*?</section>', page.text, flags=re.S)
    assert found, "no People box"
    return found.group(0)


def _options(box: str, slot: str) -> dict[str, str]:
    """``{value: text}`` of the slot's list, with the selected one under ``selected``."""
    select_tag = re.search(rf'<select [^>]*name="{slot}".*?</select>', box, flags=re.S)
    assert select_tag, f"no list for {slot}"
    found: dict[str, str] = {}
    for value, chosen, text in re.findall(
        r'<option value="([^"]*)"( selected)?>(.*?)</option>', select_tag.group(0), flags=re.S
    ):
        found[value] = text.strip()
        if chosen:
            found["selected"] = value
    return found


def _save(client: TestClient, unit_id: str, **fields: str) -> int:
    data = {**fields, "csrf_token": csrf(client)}
    return client.post(f"/units/{unit_id}/people", data=data).status_code


def _slots(factory: Factory, unit_id: str) -> Slots:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        return unit.pm_user_id, unit.inspector_user_id, unit.qa_user_id


def _changes(factory: Factory, unit_id: str) -> int:
    with factory() as s:
        rows = s.scalars(
            select(Activity).where(Activity.unit_id == unit_id, Activity.action == PEOPLE_CHANGED)
        )
        return len(list(rows))


def _edit_user(factory: Factory, user: User, **values: object) -> None:
    with factory() as s:
        stored = s.get(User, user.id)
        assert stored is not None
        for name, value in values.items():
            setattr(stored, name, value)
        s.commit()


def test_an_admin_gets_a_list_for_every_slot(
    client: TestClient, login_as: LoginAs, make_user: MakeUser, unit_id: str
) -> None:
    pm, inspector, reviewer = (
        make_user("pm"),
        make_user("field_inspector"),
        make_user("qa_reviewer"),
    )
    login_as("admin")
    box = _box(client, unit_id)
    assert f'action="/units/{unit_id}/people"' in box
    for slot, user in (("pm", pm), ("inspector", inspector), ("qa", reviewer)):
        assert _options(box, slot) == {"": "Not assigned", user.id: user.display_name,
                                       "selected": ""}  # fmt: skip
        assert f'name="was_{slot}" value=""' in box


def test_the_units_pm_picks_only_the_inspector(
    client: TestClient, login_as: LoginAs, make_user: MakeUser, factory: Factory, unit_id: str
) -> None:
    inspector = make_user("field_inspector")
    pm = login_as("pm")
    put(factory, unit_id, pm=pm)
    box = _box(client, unit_id)
    assert inspector.id in _options(box, "inspector")
    assert 'name="pm"' not in box and 'name="qa"' not in box
    assert 'name="was_pm"' not in box and 'name="was_qa"' not in box
    assert pm.display_name in box
    assert "Not assigned (an admin chooses)" in box


@pytest.mark.parametrize("role", ["field_inspector", "qa_reviewer"])
def test_others_see_names_and_no_form(
    client: TestClient,
    login_as: LoginAs,
    make_user: MakeUser,
    factory: Factory,
    unit_id: str,
    role: str,
) -> None:
    pm = make_user("pm")
    me = login_as(role)
    put(factory, unit_id, pm=pm, **{"inspector" if role == "field_inspector" else "qa": me})
    box = _box(client, unit_id)
    assert pm.display_name in box and me.display_name in box
    assert "<form" not in box and "<select" not in box
    assert "Not assigned" in box


def test_a_pm_who_is_not_this_units_pm_gets_no_form(
    client: TestClient, login_as: LoginAs, make_user: MakeUser, factory: Factory, unit_id: str
) -> None:
    me = login_as("pm", "field_inspector")
    put(factory, unit_id, pm=make_user("pm"), inspector=me)
    assert "<form" not in _box(client, unit_id)


def test_an_admin_saves_all_three_and_can_clear_one(
    client: TestClient, login_as: LoginAs, make_user: MakeUser, factory: Factory, unit_id: str
) -> None:
    pm, inspector, reviewer = (
        make_user("pm"),
        make_user("field_inspector"),
        make_user("qa_reviewer"),
    )
    login_as("admin")
    data = {"csrf_token": csrf(client), "pm": pm.id, "was_pm": "", "inspector": inspector.id,
            "was_inspector": "", "qa": reviewer.id, "was_qa": ""}  # fmt: skip
    saved = client.post(f"/units/{unit_id}/people", data=data)
    assert saved.status_code == 303 and saved.headers["location"] == f"/units/{unit_id}"
    assert _slots(factory, unit_id) == (pm.id, inspector.id, reviewer.id)
    assert _options(_box(client, unit_id), "qa")["selected"] == reviewer.id

    assert _save(client, unit_id, inspector="", was_inspector=inspector.id) == 303
    assert _slots(factory, unit_id) == (pm.id, None, reviewer.id)


def test_saving_what_is_already_there_writes_nothing(
    client: TestClient, login_as: LoginAs, make_user: MakeUser, factory: Factory, unit_id: str
) -> None:
    pm = make_user("pm")
    put(factory, unit_id, pm=pm)
    login_as("admin")
    assert _save(client, unit_id, pm=pm.id, was_pm=pm.id, qa="", was_qa="") == 303
    assert _changes(factory, unit_id) == 0


def test_a_unit_pm_cannot_choose_the_reviewer(
    client: TestClient, login_as: LoginAs, make_user: MakeUser, factory: Factory, unit_id: str
) -> None:
    inspector, reviewer = make_user("field_inspector"), make_user("qa_reviewer")
    pm = login_as("pm")
    put(factory, unit_id, pm=pm)
    status = _save(client, unit_id, inspector=inspector.id, was_inspector="", qa=reviewer.id,
                   was_qa="")  # fmt: skip
    assert status == 403
    assert _slots(factory, unit_id) == (pm.id, None, None)
    assert _changes(factory, unit_id) == 0


def test_a_change_made_since_the_page_was_opened_is_refused(
    client: TestClient, login_as: LoginAs, make_user: MakeUser, factory: Factory, unit_id: str
) -> None:
    first, second = make_user("field_inspector"), make_user("field_inspector")
    login_as("admin")
    put(factory, unit_id, inspector=first)
    assert _save(client, unit_id, inspector=second.id, was_inspector="") == 409
    assert _slots(factory, unit_id) == (None, first.id, None)


def test_a_person_without_the_role_and_a_pm_as_reviewer_are_refused(
    client: TestClient, login_as: LoginAs, make_user: MakeUser, factory: Factory, unit_id: str
) -> None:
    both = make_user("pm", "qa_reviewer")
    put(factory, unit_id, pm=both)
    login_as("admin")
    assert _save(client, unit_id, inspector=both.id, was_inspector="") == 422
    assert _save(client, unit_id, inspector="no-such-user", was_inspector="") == 422
    assert _save(client, unit_id, qa=both.id, was_qa="") == 422
    assert _save(client, unit_id) == 422  # no slot named
    assert _slots(factory, unit_id) == (both.id, None, None)


def test_reviewer_choices_leave_out_anyone_who_is_or_was_the_pm(
    client: TestClient, login_as: LoginAs, make_user: MakeUser, factory: Factory, unit_id: str
) -> None:
    former, now = make_user("pm", "qa_reviewer"), make_user("pm", "qa_reviewer")
    free = make_user("qa_reviewer")
    put(factory, unit_id, pm=former)
    login_as("admin")
    assert _save(client, unit_id, pm=now.id, was_pm=former.id) == 303
    offered = _options(_box(client, unit_id), "qa")
    assert set(offered) == {"", free.id, "selected"}


@pytest.mark.parametrize(
    ("values", "note"),
    [
        ({"active": False}, "no longer active"),
        ({"roles": ["pm"]}, "no longer holds the role"),
    ],
)
def test_a_person_who_no_longer_counts_is_flagged_and_kept(
    client: TestClient,
    login_as: LoginAs,
    make_user: MakeUser,
    factory: Factory,
    unit_id: str,
    values: dict[str, object],
    note: str,
) -> None:
    gone, pm = make_user("field_inspector"), make_user("pm")
    put(factory, unit_id, inspector=gone)
    _edit_user(factory, gone, **values)
    login_as("admin")
    box = _box(client, unit_id)
    assert note in box
    assert _options(box, "inspector")["selected"] == gone.id
    # Saving the whole form with another slot changed leaves them where they are.
    assert _save(client, unit_id, pm=pm.id, was_pm="", inspector=gone.id,
                 was_inspector=gone.id) == 303  # fmt: skip
    assert _slots(factory, unit_id) == (pm.id, gone.id, None)


def test_the_note_is_shown_to_those_who_cannot_change_it(
    client: TestClient, login_as: LoginAs, make_user: MakeUser, factory: Factory, unit_id: str
) -> None:
    gone = make_user("qa_reviewer")
    me = login_as("field_inspector")
    put(factory, unit_id, inspector=me, qa=gone)
    _edit_user(factory, gone, active=False)
    box = _box(client, unit_id)
    assert gone.display_name in box and "no longer active" in box


def test_names_are_escaped(
    client: TestClient, login_as: LoginAs, make_user: MakeUser, factory: Factory, unit_id: str
) -> None:
    hostile = make_user("field_inspector")
    _edit_user(factory, hostile, display_name='"><script>alert(1)</script>')
    login_as("admin")
    assert "<script>alert" not in _box(client, unit_id)
    put(factory, unit_id, inspector=hostile)
    box = _box(client, unit_id)
    assert "<script>alert" not in box and "&lt;script&gt;" in box


def test_people_who_share_a_name_are_told_apart_by_email(
    client: TestClient, login_as: LoginAs, make_user: MakeUser, factory: Factory, unit_id: str
) -> None:
    first, second = make_user("field_inspector"), make_user("field_inspector")
    other = make_user("field_inspector")
    _edit_user(factory, first, display_name="Sam Field")
    _edit_user(factory, second, display_name="sam field")
    login_as("admin")
    offered = _options(_box(client, unit_id), "inspector")
    assert offered[first.id] == f"Sam Field ({first.email})"
    assert offered[second.id] == f"sam field ({second.email})"
    assert offered[other.id] == other.display_name  # no address where the name is enough
