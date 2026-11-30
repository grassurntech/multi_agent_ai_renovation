"""Units and their stage. Every stage change goes through ``apply_event`` and is audited.

The caller owns the transaction: these functions flush but never commit.
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.db.models import StageEvent, Unit
from reno_agents.domain.enums import Event, Stage
from reno_agents.domain.lifecycle import TransitionContext, transition


def create_unit(s: Session, *, code: str, label: str, pm_user_id: str | None = None) -> Unit:
    """Add a unit in stage ``draft``. A duplicate ``code`` raises ``IntegrityError`` on flush."""
    unit = Unit(code=code, label=label, pm_user_id=pm_user_id, stage=Stage.DRAFT.value)
    s.add(unit)
    s.flush()
    return unit


def apply_event(
    s: Session,
    unit_id: str,
    event: Event,
    *,
    actor_id: str | None,
    ctx: TransitionContext | None = None,
    note: str | None = None,
) -> Stage:
    """Move the unit by ``event`` and write one ``StageEvent``. Returns the new stage.

    The unit row is locked (``SELECT … FOR UPDATE`` where the database supports it) and re-read,
    so the transition starts from the stored stage, not a stale copy in the session.
    ``InvalidTransition`` / ``GuardFailed`` propagate before anything is written. An unknown
    ``unit_id`` raises ``LookupError``.

    The re-read overwrites unflushed changes to this ``Unit``: with autoflush off (inside
    ``no_autoflush``), flush them before calling this.
    """
    unit = s.scalars(
        select(Unit)
        .where(Unit.id == unit_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()
    if unit is None:
        raise LookupError(f"unit {unit_id!r} not found")
    from_stage = Stage(unit.stage)
    to_stage = transition(from_stage, event, ctx or TransitionContext())
    s.add(
        StageEvent(
            unit_id=unit.id,
            event=Event(event).value,
            from_stage=from_stage.value,
            to_stage=to_stage.value,
            actor_user_id=actor_id,
            note=note,
        )
    )
    unit.stage = to_stage.value
    s.flush()
    return to_stage
