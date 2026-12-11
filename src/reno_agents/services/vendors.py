"""The company vendor list (delivery and oversight §5).

PMs and admins add and edit vendors; only an admin deactivates one, which keeps its history and
stops new work going to it. Vendors never sign in. These functions flush but never commit.
"""

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.calc.schedule import TRADE_ORDER
from reno_agents.db.models import User, Vendor
from reno_agents.services.access import ADMIN, PM, holds
from reno_agents.services.planning import clean_text

NAME_MAX = 120
CONTACT_MAX = 120
PHONE_MAX = 40
EMAIL_MAX = 254
NOTE_MAX = 500


@dataclass(frozen=True)
class VendorInput:
    name: str
    trades: tuple[str, ...]
    contact_name: str
    phone: str
    email: str
    note: str


def add_vendor(s: Session, data: VendorInput, *, actor_id: str) -> Vendor:
    """Add a vendor. ``ValueError`` for a bad field or a name already taken (any case)."""
    _require_editor(s, actor_id)
    vendor = Vendor(created_by=actor_id, **_checked(s, data, vendor_id=None))
    s.add(vendor)
    s.flush()
    return vendor


def edit_vendor(s: Session, vendor_id: str, data: VendorInput, *, actor_id: str) -> Vendor:
    _require_editor(s, actor_id)
    vendor = _vendor(s, vendor_id)
    for field, value in _checked(s, data, vendor_id=vendor.id).items():
        setattr(vendor, field, value)
    s.flush()
    return vendor


def set_vendor_active(s: Session, vendor_id: str, active: bool, *, actor_id: str) -> Vendor:
    if not holds(_user(s, actor_id), ADMIN):
        raise PermissionError("only an admin can deactivate a vendor")
    vendor = _vendor(s, vendor_id)
    vendor.active = active
    s.flush()
    return vendor


def active_vendors(s: Session) -> list[Vendor]:
    """The vendors who can be given new work, by name."""
    rows = s.scalars(select(Vendor).where(Vendor.active.is_(True)))
    return sorted(rows, key=lambda v: (v.name_key, v.id))


def _checked(s: Session, data: VendorInput, *, vendor_id: str | None) -> dict[str, object]:
    """The columns to store, or ``ValueError``."""
    name = _text(data.name, "name", NAME_MAX)
    if not name:
        raise ValueError("A vendor needs a name")
    # NFKC first, so two spellings that look the same on screen are the same name.
    key = unicodedata.normalize("NFKC", name).casefold()
    taken = s.scalars(select(Vendor.id).where(Vendor.name_key == key)).first()
    if taken is not None and taken != vendor_id:
        raise ValueError("A vendor with this name already exists")
    return {
        "name": name,
        "name_key": key,
        "trades": _trades(data.trades),
        "contact_name": _text(data.contact_name, "contact name", CONTACT_MAX),
        "phone": _text(data.phone, "phone", PHONE_MAX),
        "email": _email(data.email),
        "note": _text(data.note, "note", NOTE_MAX),
    }


def _text(value: str, label: str, limit: int) -> str:
    text = clean_text(value)
    if len(text) > limit:
        raise ValueError(f"The {label} can be at most {limit} characters")
    return text


def _trades(trades: Sequence[str]) -> list[str]:
    chosen = set(trades)
    if unknown := chosen - set(TRADE_ORDER):
        raise ValueError(f"Unknown trade: {clean_text(sorted(unknown)[0])[:40]}")
    if not chosen:
        raise ValueError("Choose at least one trade")
    return [trade for trade in TRADE_ORDER if trade in chosen]


def _email(value: str) -> str:
    email = _text(value, "email", EMAIL_MAX)
    if email:
        local, at, domain = email.partition("@")
        if not (local and at and domain) or "@" in domain or " " in email:
            raise ValueError("The email must look like name@example.com")
    return email


def _require_editor(s: Session, user_id: str) -> None:
    user = _user(s, user_id)
    if not (holds(user, PM) or holds(user, ADMIN)):
        raise PermissionError("only a PM or an admin can change vendors")


def _user(s: Session, user_id: str) -> User | None:
    return s.get(User, user_id) if isinstance(user_id, str) else None


def _vendor(s: Session, vendor_id: str) -> Vendor:
    vendor = s.get(Vendor, vendor_id) if isinstance(vendor_id, str) else None
    if vendor is None:
        raise LookupError(f"vendor {vendor_id!r} not found")
    return vendor
