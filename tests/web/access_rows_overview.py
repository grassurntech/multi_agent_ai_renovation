"""Access-matrix rows for ``web/routes/unit_dates.py`` (user testing batch 4).

The harness assigns the row's user to the unit; "only this unit's PM" and the leasing rules are
tested in ``test_overview_web.py`` and ``tests/services/test_unit_dates.py``.
"""

from collections.abc import Callable, Mapping
from datetime import date

from access_matrix import Row, World

from reno_agents.db.models import Unit, User

PM = frozenset({"pm"})
LEASING = frozenset({"leasing", "admin"})
MOVE_IN = PM | LEASING
SEE_OTHER = frozenset({303})


def _unit_in(stage: str, **fields: object) -> Callable[[World, User | None], Mapping[str, str]]:
    def params(world: World, user: User | None) -> Mapping[str, str]:
        with world.factory() as s:
            unit = s.get(Unit, world.unit_id)
            assert unit is not None
            unit.stage = stage
            for name, value in fields.items():
                setattr(unit, name, value)
            s.commit()
        return {"unit_id": world.unit_id}

    return params


ROWS: list[Row] = [
    Row(
        "POST",
        "/units/{unit_id}/ready-by",
        PM,
        ok=SEE_OTHER,
        data={"ready_by": ""},
        params=_unit_in("in_progress"),
    ),
    Row(
        "POST",
        "/units/{unit_id}/move-in",
        MOVE_IN,
        ok=SEE_OTHER,
        data={"move_in_on": ""},
        params=_unit_in("ready_to_lease"),
    ),
    Row(
        "POST",
        "/leasing/{unit_id}/leased",
        LEASING,
        ok=SEE_OTHER,
        params=_unit_in("ready_to_lease"),
    ),
    Row(
        "POST",
        "/leasing/{unit_id}/leased/undo",
        LEASING,
        ok=SEE_OTHER,
        params=_unit_in("ready_to_lease", leased_on=date(2026, 12, 1)),
    ),
]
