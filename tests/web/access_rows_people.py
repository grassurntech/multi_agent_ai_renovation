"""Access-matrix rows for ``web/routes/people.py``: the People box on the unit page.

The row saves an unchanged, empty inspector, the one slot both an admin and the unit's PM may
set. Who may change which slot is tested in ``test_people.py``.
"""

from collections.abc import Mapping

from access_matrix import Row, World

from reno_agents.db.models import User


def _unit(world: World, user: User | None) -> Mapping[str, str]:
    return {"unit_id": world.unit_id}


ROWS: list[Row] = [
    Row(
        "POST",
        "/units/{unit_id}/people",
        frozenset({"admin", "pm"}),
        ok=frozenset({303}),
        data={"inspector": "", "was_inspector": ""},
        params=_unit,
    ),
]
