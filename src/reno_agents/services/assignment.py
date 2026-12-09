"""Assigning a unit's project manager, field inspector and QA reviewer (design: unit-assignment).

An admin may change any slot, the unit's PM only the inspector. The reviewer is never the PM or
anyone who was or acted as one. Every change is written to the unit's activity.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from sqlalchemy.orm import Session

from reno_agents.db.models import Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.domain.lifecycle import GuardFailed
from reno_agents.services.access import ADMIN, INSPECTOR, PM, REVIEWER, holds, is_pm
from reno_agents.services.activity import PEOPLE_CHANGED, log_activity
from reno_agents.services.planning import lock_unit
from reno_agents.services.qa_review import barred_reviewers

Slot = Literal["pm", "inspector", "qa"]


@dataclass(frozen=True)
class SlotInfo:
    column: str  # the column of ``units``
    role: str  # what its person must hold
    title: str


SLOTS: dict[Slot, SlotInfo] = {
    "pm": SlotInfo("pm_user_id", PM, "Project manager"),
    "inspector": SlotInfo("inspector_user_id", INSPECTOR, "Field inspector"),
    "qa": SlotInfo("qa_user_id", REVIEWER, "QA reviewer"),
}

CHANGED_ELSEWHERE = "Someone else changed the people on this unit. Reload and try again."
CANNOT_REVIEW = "The unit's PM, or anyone who has acted as its PM, cannot review it."


def set_people(
    s: Session,
    unit_id: str,
    *,
    actor_id: str,
    changes: Mapping[Slot, tuple[str | None, str | None]],
) -> list[Slot]:
    """Change the slots in ``changes``, each ``(what the actor saw, who it should be)``.

    Returns the slots that changed. Everything is checked before anything is written:
    ``PermissionError`` (not theirs to change), ``GuardFailed`` (someone changed it since),
    ``ValueError`` (not an eligible person), ``LookupError`` (no such unit).
    """
    if not changes or not set(changes) <= set(SLOTS):
        raise ValueError(f"the slots are {', '.join(SLOTS)}")
    unit = lock_unit(s, unit_id)
    _require_assigner(unit, s.get(User, actor_id), set(changes))

    stored: dict[Slot, str | None] = {
        slot: getattr(unit, info.column) for slot, info in SLOTS.items()
    }
    if any(stored[slot] != seen for slot, (seen, _) in changes.items()):
        raise GuardFailed([CHANGED_ELSEWHERE])
    new: dict[Slot, str | None] = {
        slot: changes[slot][1]
        for slot in SLOTS
        if slot in changes and changes[slot][1] != stored[slot]
    }
    for slot, user_id in new.items():
        if user_id is not None and not holds(s.get(User, user_id), SLOTS[slot].role):
            raise ValueError(
                f"The {SLOTS[slot].title.lower()} must be an active user with that role."
            )
    _require_separation(s, unit, {**stored, **new}, set(new))

    for slot, user_id in new.items():
        setattr(unit, SLOTS[slot].column, user_id)
        log_activity(
            s,
            unit.id,
            actor_id=actor_id,
            action=PEOPLE_CHANGED,
            detail={"slot": slot, "from_id": stored[slot], "to_id": user_id},
        )
    s.flush()
    return list(new)


def missing_people(unit: Unit, users: Mapping[str, User]) -> list[Slot]:
    """The slots that are empty or whose person no longer counts. A unit that is ready to lease
    needs nobody. ``users`` holds the people by id, so a list of units loads them once."""
    if unit.stage == Stage.READY_TO_LEASE:
        return []
    missing: list[Slot] = []
    for slot, info in SLOTS.items():
        user_id = getattr(unit, info.column)
        if user_id is None or not holds(users.get(user_id), info.role):
            missing.append(slot)
    return missing


def _require_assigner(unit: Unit, actor: User | None, slots: set[Slot]) -> None:
    if holds(actor, ADMIN):
        return
    if actor is not None and is_pm(unit, actor) and slots == {"inspector"}:
        return
    raise PermissionError("only an admin, or the unit's PM for the inspector, can assign people")


def _require_separation(
    s: Session, unit: Unit, after: Mapping[Slot, str | None], changed: set[Slot]
) -> None:
    """The reviewer is never someone who ran the unit's work. A save that leaves both the PM and
    the reviewer alone is not refused for what was already there."""
    reviewer = after["qa"]
    if reviewer is None or not changed & {"pm", "qa"}:
        return
    if reviewer == after["pm"] or ("qa" in changed and reviewer in barred_reviewers(s, unit)):
        raise ValueError(CANNOT_REVIEW)
