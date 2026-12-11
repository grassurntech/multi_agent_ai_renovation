"""The company vendor list (delivery and oversight §5). Every vendor here is made up."""

from dataclasses import replace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.db.models import User, Vendor
from reno_agents.services.vendors import (
    CONTACT_MAX,
    EMAIL_MAX,
    NAME_MAX,
    NOTE_MAX,
    PHONE_MAX,
    VendorInput,
    active_vendors,
    add_vendor,
    edit_vendor,
    set_vendor_active,
)

PAINTER = VendorInput(
    name="Bright Paint Co",
    trades=("paint", "repairs"),
    contact_name="Sam Sample",
    phone="000 000 0000",
    email="office@example.com",
    note="Prefers mornings.",
)


def _user(s: Session, email: str, roles: list[str], *, active: bool = True) -> User:
    user = User(email=email, display_name=email.split("@")[0], roles=roles, active=active)
    s.add(user)
    s.flush()
    return user


@pytest.fixture
def pm(session: Session) -> User:
    return _user(session, "pm@example.com", ["pm"])


@pytest.fixture
def admin(session: Session) -> User:
    return _user(session, "admin@example.com", ["admin"])


def test_pm_adds_vendor(session: Session, pm: User) -> None:
    vendor = add_vendor(session, PAINTER, actor_id=pm.id)

    assert (vendor.name, vendor.name_key, vendor.active) == (
        "Bright Paint Co",
        "bright paint co",
        True,
    )
    assert vendor.trades == ["repairs", "paint"]  # in the order work happens
    assert (vendor.contact_name, vendor.phone, vendor.email, vendor.note) == (
        "Sam Sample",
        "000 000 0000",
        "office@example.com",
        "Prefers mornings.",
    )
    assert vendor.created_by == pm.id


def test_admin_adds_vendor_with_only_a_name_and_trade(session: Session, admin: User) -> None:
    vendor = add_vendor(
        session, VendorInput("Floor Folk", ("flooring",), "", "", "", ""), actor_id=admin.id
    )

    assert (vendor.contact_name, vendor.phone, vendor.email, vendor.note) == ("", "", "", "")


def test_text_is_put_on_one_line_without_control_characters(session: Session, pm: User) -> None:
    data = replace(PAINTER, name="  Bright\n Paint\x00  Co  ", note="line one\r\nline two")

    vendor = add_vendor(session, data, actor_id=pm.id)

    assert (vendor.name, vendor.note) == ("Bright Paint Co", "line one line two")


@pytest.mark.parametrize("name", ["bright paint co", "BRIGHT PAINT CO", "  Bright  Paint Co "])
def test_duplicate_name_any_case_refused(session: Session, pm: User, name: str) -> None:
    add_vendor(session, PAINTER, actor_id=pm.id)

    with pytest.raises(ValueError, match="A vendor with this name already exists"):
        add_vendor(session, replace(PAINTER, name=name), actor_id=pm.id)

    assert len(list(session.scalars(select(Vendor)))) == 1


def test_unknown_trade_refused(session: Session, pm: User) -> None:
    with pytest.raises(ValueError, match="Unknown trade"):
        add_vendor(session, replace(PAINTER, trades=("paint", "roofing")), actor_id=pm.id)


def test_a_vendor_needs_a_trade(session: Session, pm: User) -> None:
    with pytest.raises(ValueError, match="at least one trade"):
        add_vendor(session, replace(PAINTER, trades=()), actor_id=pm.id)


@pytest.mark.parametrize("name", ["", "   ", "\x00\x01"])
def test_a_vendor_needs_a_name(session: Session, pm: User, name: str) -> None:
    with pytest.raises(ValueError, match="needs a name"):
        add_vendor(session, replace(PAINTER, name=name), actor_id=pm.id)


@pytest.mark.parametrize(
    ("field", "limit", "label"),
    [
        ("name", NAME_MAX, "name"),
        ("contact_name", CONTACT_MAX, "contact name"),
        ("phone", PHONE_MAX, "phone"),
        ("note", NOTE_MAX, "note"),
    ],
)
def test_too_long_a_field_is_refused_not_cut(
    session: Session, pm: User, field: str, limit: int, label: str
) -> None:
    with pytest.raises(ValueError, match=f"The {label} can be at most {limit} characters"):
        add_vendor(session, replace(PAINTER, **{field: "x" * (limit + 1)}), actor_id=pm.id)


@pytest.mark.parametrize(
    "email", ["office", "a@b@example.com", "of fice@example.com", "@example.com", "office@"]
)
def test_a_bad_email_is_refused(session: Session, pm: User, email: str) -> None:
    with pytest.raises(ValueError, match="email"):
        add_vendor(session, replace(PAINTER, email=email), actor_id=pm.id)


def test_too_long_an_email_is_refused(session: Session, pm: User) -> None:
    email = "x" * EMAIL_MAX + "@example.com"

    with pytest.raises(ValueError, match="email"):
        add_vendor(session, replace(PAINTER, email=email), actor_id=pm.id)


@pytest.mark.parametrize("role", ["asset_manager", "field_inspector", "qa_reviewer", "leasing"])
def test_other_roles_cannot_add_or_edit(session: Session, pm: User, role: str) -> None:
    vendor = add_vendor(session, PAINTER, actor_id=pm.id)
    other = _user(session, f"{role}@example.com", [role])

    with pytest.raises(PermissionError):
        add_vendor(session, replace(PAINTER, name="Another Co"), actor_id=other.id)
    with pytest.raises(PermissionError):
        edit_vendor(session, vendor.id, replace(PAINTER, name="Renamed"), actor_id=other.id)


def test_an_inactive_pm_cannot_add(session: Session) -> None:
    gone = _user(session, "gone@example.com", ["pm"], active=False)

    with pytest.raises(PermissionError):
        add_vendor(session, PAINTER, actor_id=gone.id)


def test_pm_edits_vendor_and_may_keep_its_name(session: Session, pm: User) -> None:
    vendor = add_vendor(session, PAINTER, actor_id=pm.id)

    edit_vendor(
        session, vendor.id, replace(PAINTER, name="Bright Paint Co.", trades=("paint",)),
        actor_id=pm.id,
    )  # fmt: skip
    edit_vendor(
        session, vendor.id, replace(PAINTER, name="BRIGHT PAINT CO.", phone=""), actor_id=pm.id
    )

    assert (vendor.name, vendor.name_key, vendor.phone) == (
        "BRIGHT PAINT CO.",
        "bright paint co.",
        "",
    )


def test_a_vendor_cannot_take_anothers_name(session: Session, pm: User) -> None:
    add_vendor(session, PAINTER, actor_id=pm.id)
    other = add_vendor(session, replace(PAINTER, name="Floor Folk"), actor_id=pm.id)

    with pytest.raises(ValueError, match="already exists"):
        edit_vendor(session, other.id, replace(PAINTER, name="bright paint co"), actor_id=pm.id)

    assert other.name == "Floor Folk"


def test_unknown_vendor_is_lookup_error(session: Session, pm: User, admin: User) -> None:
    with pytest.raises(LookupError):
        edit_vendor(session, "no-such-vendor", PAINTER, actor_id=pm.id)
    with pytest.raises(LookupError):
        set_vendor_active(session, "no-such-vendor", False, actor_id=admin.id)


def test_only_admin_deactivates(session: Session, pm: User, admin: User) -> None:
    vendor = add_vendor(session, PAINTER, actor_id=pm.id)

    with pytest.raises(PermissionError):
        set_vendor_active(session, vendor.id, False, actor_id=pm.id)
    assert vendor.active is True

    set_vendor_active(session, vendor.id, False, actor_id=admin.id)
    assert vendor.active is False
    set_vendor_active(session, vendor.id, True, actor_id=admin.id)
    assert vendor.active is True


def test_inactive_vendor_not_in_active_list(session: Session, pm: User, admin: User) -> None:
    first = add_vendor(session, replace(PAINTER, name="zeta Works"), actor_id=pm.id)
    add_vendor(session, replace(PAINTER, name="Alpha Works"), actor_id=pm.id)
    gone = add_vendor(session, replace(PAINTER, name="Middle Works"), actor_id=pm.id)
    set_vendor_active(session, gone.id, False, actor_id=admin.id)

    assert [v.name for v in active_vendors(session)] == ["Alpha Works", first.name]
