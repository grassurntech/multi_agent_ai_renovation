"""Adversarial re-check of the review fixes (e759572..0bcd417): asset-manager visibility, the People
save, emails beside shared names, job status links and pending counts. No model is called.
"""

import re
import unicodedata
from collections.abc import Callable
from decimal import Decimal

import pytest
from assign_support import put
from conftest import PASSWORD, csrf, login
from fastapi.testclient import TestClient
from plan_support import (
    TODAY,
    make_planned_unit,
    pending_change_request,
    pin_today,  # noqa: F401  (fixture)
    submit_through_service,
)
from seed_units import add_unit
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from tracking_support import pin_tracking_today

from reno_agents.config import Settings
from reno_agents.db.models import Approval, Job, PurchaseOrder, Unit, User
from reno_agents.services.access import can_see
from reno_agents.services.daily import _count
from reno_agents.services.users import create_user

pytestmark = pytest.mark.usefixtures("pin_today", "pin_tracking_today")
_ = pin_tracking_today

MakeUser = Callable[..., User]
Factory = sessionmaker[Session]


def _sign_in(client: TestClient, user: User) -> None:
    client.cookies.clear()
    assert login(client, user.email, PASSWORD) == 303


def _sees(factory: Factory, user: User, unit_id: str) -> bool:
    with factory() as s:
        return can_see(s, s.get(User, user.id), unit_id)


# --- asset-manager visibility, with the rows the services really write ---------------------------


@pytest.mark.parametrize("verdict", ["approve", "reject"])
def test_only_a_persons_decision_keeps_an_asset_manager_on_a_unit(
    client: TestClient,
    factory: Factory,
    make_user: MakeUser,
    web_settings: Settings,
    verdict: str,
) -> None:
    both = make_user("pm", "asset_manager")  # the former PM who asked
    decider, bystander, new_pm = (
        make_user("asset_manager"),
        make_user("asset_manager"),
        make_user("pm"),
    )
    planned = make_planned_unit(factory, web_settings, pm_user_id=both.id, code="DEC-1")
    submit_through_service(
        factory, web_settings, planned, pm_id=both.id, odd_estimate="40000"
    )  # over the threshold: pending
    put(factory, planned.unit_id, pm=new_pm)
    users = (both, decider, bystander)
    assert [_sees(factory, u, planned.unit_id) for u in users] == [True, True, True]  # waiting
    with factory() as s:
        approval_id = s.scalars(
            select(Approval.id).where(Approval.unit_id == planned.unit_id)
        ).one()
    _sign_in(client, decider)
    r = client.post(
        f"/approvals/{approval_id}/decide",
        data={"decision": verdict, "note": "n", "csrf_token": csrf(client)},
    )
    assert r.status_code == 303, r.text[:300]
    assert [_sees(factory, u, planned.unit_id) for u in users] == [False, True, False]


def test_a_pending_change_request_opens_then_closes_the_unit(
    factory: Factory, make_user: MakeUser, web_settings: Settings
) -> None:
    pm, am = make_user("pm"), make_user("asset_manager")
    planned = make_planned_unit(factory, web_settings, pm_user_id=pm.id, code="CR-1")
    pending_change_request(factory, web_settings, planned, pm_id=pm.id)
    assert _sees(factory, am, planned.unit_id)
    with factory() as s:  # the auto plan approval of the PM must not count once they hold the role
        s.get(User, pm.id).roles = ["asset_manager"]
        for row in s.scalars(select(Approval).where(Approval.decision == "pending")):
            row.decision = "rejected"
            row.decided_by = am.id
        s.commit()
    assert not _sees(factory, pm, planned.unit_id)
    assert _sees(factory, am, planned.unit_id)
    assert TODAY


# --- the People save ----------------------------------------------------------------------------


def test_incomplete_people_posts_write_nothing_and_leak_nothing(
    client: TestClient, factory: Factory, make_user: MakeUser
) -> None:
    admin, pm = make_user("admin"), make_user("pm")
    reviewer, inspector = make_user("qa_reviewer"), make_user("field_inspector")
    stranger = make_user("pm")
    unit_id = add_unit(factory, "INC-1", pm_user_id=pm.id)
    put(factory, unit_id, qa=reviewer)
    url = f"/units/{unit_id}/people"
    _sign_in(client, admin)
    head = {"X-CSRF-Token": csrf(client)}
    good = {"was_inspector": "", "inspector": inspector.id}
    attempts = {
        "file slot": dict(data={"was_qa": reviewer.id}, files={"qa": ("x", b"x")}),
        # filename="" written by hand: httpx drops an empty filename, making a plain text field
        "empty filename": dict(
            content=(
                f'--b\r\nContent-Disposition: form-data; name="was_qa"\r\n\r\n{reviewer.id}\r\n'
                '--b\r\nContent-Disposition: form-data; name="qa"; filename=""\r\n\r\n\r\n'
                "--b--\r\n"
            ).encode(),
        ),
        "file was": dict(data={"qa": ""}, files={"was_qa": ("x", b"x")}),
        "missing slot": dict(data={"was_qa": reviewer.id}),
        "good beside missing": dict(data={**good, "was_qa": reviewer.id}),
        "good beside file": dict(data={**good, "was_pm": pm.id}, files={"pm": ("x", b"x")}),
    }
    multipart = {"Content-Type": "multipart/form-data; boundary=b"}

    def send(headers: dict[str, str], kwargs: dict) -> int:
        extra = multipart if "content" in kwargs else {}
        return client.post(url, headers={**headers, **extra}, **kwargs).status_code

    for name, kwargs in attempts.items():
        assert send(head, kwargs) == 422, name
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert (unit.pm_user_id, unit.inspector_user_id, unit.qa_user_id) == (
            pm.id,
            None,
            reviewer.id,
        )
    _sign_in(client, stranger)
    head = {"X-CSRF-Token": csrf(client)}
    for kwargs in attempts.values():
        assert send(head, kwargs) == 404


# --- emails beside shared names -----------------------------------------------------------------


def _named(factory: Factory, email: str, name: str, *roles: str) -> User:
    with factory() as s:
        user = create_user(s, email=email, display_name=name, roles=list(roles), password=PASSWORD)
        s.commit()
        return user


def test_only_an_admin_or_the_units_pm_is_shown_a_namesakes_email(
    client: TestClient, factory: Factory, make_user: MakeUser
) -> None:
    roles = ("field_inspector", "pm", "qa_reviewer")
    a = _named(factory, "canary-7f3a-a@example.com", "Sam Same", *roles)
    b = _named(factory, "canary-7f3a-b@example.com", "Sam Same", *roles)
    admin, unit_pm = make_user("admin"), make_user("pm")
    inspector, reviewer = make_user("field_inspector"), make_user("qa_reviewer")
    am = make_user("asset_manager")
    other_pm = make_user("pm", "asset_manager")
    unit_id = add_unit(factory, "EM-1", pm_user_id=unit_pm.id)
    put(factory, unit_id, inspector=a, qa=b)
    with factory() as s:
        s.add(Approval(unit_id=unit_id, kind="scope", total=Decimal("1"), decision="pending"))
        s.commit()

    def shown(viewer: User) -> int:
        _sign_in(client, viewer)
        pages = [client.get(f"/units/{unit_id}")]
        pages += [client.get(f"/units/{unit_id}/_{n}") for n in ("audit", "approvals", "jobs")]
        pages.append(client.get("/"))
        return sum(p.text.count("canary-7f3a") for p in pages)

    assert shown(admin) > 0 and shown(unit_pm) > 0
    for viewer in (inspector, reviewer, am, other_pm):
        assert shown(viewer) == 0, viewer.email
    # The unit's PM is only offered the inspector list.
    _sign_in(client, unit_pm)
    page = client.get(f"/units/{unit_id}").text
    assert 'name="pm"' not in page and 'name="qa"' not in page


LOOKALIKES = {
    "double space": ("Sam Field", "Sam  Field"),
    "composed and decomposed": ("René", unicodedata.normalize("NFD", "René")),
    "no-break space": ("Sam Field", "Sam Field"),
    "zero width": ("Sam Field", "Sam Fie​ld"),
}


@pytest.mark.xfail(reason="Low: names that look alike get no email", strict=True)
@pytest.mark.parametrize("case", sorted(LOOKALIKES))
def test_names_that_look_alike_are_told_apart(
    client: TestClient, factory: Factory, make_user: MakeUser, case: str
) -> None:
    first, second = LOOKALIKES[case]
    a = _named(factory, "a@example.com", first, "field_inspector")
    b = _named(factory, "b@example.com", second, "field_inspector")
    _sign_in(client, make_user("admin"))
    unit_id = add_unit(factory, "LA-1")
    page = client.get(f"/units/{unit_id}").text
    assert a.email in page and b.email in page


@pytest.mark.xfail(reason="Low: the audit line names two namesakes identically", strict=True)
def test_the_audit_line_tells_namesakes_apart(
    client: TestClient, factory: Factory, make_user: MakeUser
) -> None:
    a = _named(factory, "a@example.com", "Sam Same", "field_inspector")
    b = _named(factory, "b@example.com", "Sam Same", "field_inspector")
    _sign_in(client, make_user("admin"))
    unit_id = add_unit(factory, "AU-1")
    put(factory, unit_id, inspector=a)
    r = client.post(
        f"/units/{unit_id}/people",
        data={"was_inspector": a.id, "inspector": b.id, "csrf_token": csrf(client)},
    )
    assert r.status_code == 303
    audit = client.get(f"/units/{unit_id}/_audit").text
    line = re.search(r"Field inspector: [^<]+", audit)
    assert line
    before, after = line.group(0).split(": ", 1)[1].split(" → ")
    assert before.strip() != after.strip(), line.group(0)


# --- job status links ---------------------------------------------------------------------------


WHO = {
    "admin": (("admin",), None),
    "unit pm": (("pm",), "pm"),
    "inspector": (("field_inspector",), "inspector"),
    "inspector who is a pm": (("field_inspector", "pm"), "inspector"),
    "reviewer": (("qa_reviewer",), "qa"),
    "reviewer who is a pm": (("qa_reviewer", "pm"), "qa"),
    "reviewer who is an inspector elsewhere": (("qa_reviewer", "field_inspector"), "qa"),
    "asset manager": (("asset_manager",), None),
    "pm role gone": (("field_inspector",), "pm+inspector"),
}


@pytest.mark.parametrize("who", sorted(WHO))
def test_every_job_link_offered_opens_for_that_viewer(
    client: TestClient, factory: Factory, make_user: MakeUser, who: str
) -> None:
    roles, slot = WHO[who]
    viewer = make_user(*roles)
    unit_id = add_unit(factory, "JL-1", stage="planned")
    if slot:
        put(factory, unit_id, **{name: viewer for name in slot.split("+")})
    with factory() as s:
        s.add_all(
            [Job(kind=k, unit_id=unit_id, status="done", payload={})
             for k in ("assess_unit", "plan_unit", "qa_unit")]
        )  # fmt: skip
        if "asset_manager" in roles:
            s.add(Approval(unit_id=unit_id, kind="scope", total=Decimal("1"), decision="pending"))
        s.commit()
    _sign_in(client, viewer)
    partial = client.get(f"/units/{unit_id}/_jobs", headers={"HX-Request": "true"})
    assert partial.status_code == 200
    links = re.findall(r'<a href="([^"]+)">see the result', partial.text)
    for link in links:
        assert client.get(link).status_code == 200, (who, link)
    expected = set()
    if slot and ("inspector" in slot and "field_inspector" in roles):
        expected.add(f"/units/{unit_id}/issues")
    if slot == "pm" and "pm" in roles:
        expected.add(f"/units/{unit_id}/issues")
    if {"pm", "asset_manager", "admin"} & set(roles):
        expected.add(f"/units/{unit_id}/plan")
    assert set(links) == expected, (who, links)


# --- pending counts -----------------------------------------------------------------------------


def test_pending_counts_match_sql_and_take_any_number_of_units(factory: Factory) -> None:
    ids = [add_unit(factory, f"CNT-{i}") for i in range(12)]
    with factory() as s:
        for i, unit_id in enumerate(ids):
            for j in range(i % 4):
                s.add(Approval(unit_id=unit_id, kind="scope", total=Decimal("1"),
                               decision="pending" if j else "auto"))  # fmt: skip
                s.add(PurchaseOrder(unit_id=unit_id, supplier=f"s{j}", total=Decimal("1"),
                                    status="draft" if j != 1 else "issued"))  # fmt: skip
        s.commit()
    with factory() as s:
        for only in ([], ids[:1], ids[3:9], ids, ids + ids):
            for model, condition in (
                (Approval, Approval.decision == "pending"),
                (PurchaseOrder, PurchaseOrder.status == "draft"),
            ):
                expected = s.scalar(
                    select(func.count()).select_from(model)
                    .where(condition, model.unit_id.in_(only))
                )  # fmt: skip
                assert _count(s, model, condition, only) == expected
        many = ids + [f"ghost-{i}" for i in range(200_000)]
        assert _count(s, Approval, Approval.decision == "pending", many) == _count(
            s, Approval, Approval.decision == "pending"
        )
