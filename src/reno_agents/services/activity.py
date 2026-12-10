"""The unit's audit trail for human actions that aren't stage changes.

Stage changes are ``stage_events``; everything else a person does to a unit (an installed item,
a task status, a linked procurement line) is one ``activity`` row. The unit page merges both.
"""

import json
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from reno_agents.db.models import Activity, Unit

ACTION_MAX = 64


def _jsonable(value: Any) -> Any:
    if isinstance(value, (Decimal, date, datetime)):
        return value.isoformat() if isinstance(value, (date, datetime)) else str(value)
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


# A change of a unit's PM, inspector or reviewer: detail is slot, from_id, to_id.
PEOPLE_CHANGED = "people_changed"
# A scope line changed: detail is line_id and changes ({field: [old, new]}).
LINE_EDITED = "scope_line_edited"


def log_activity(
    s: Session,
    unit_id: str,
    *,
    actor_id: str | None,
    action: str,
    detail: Mapping[str, Any],
) -> None:
    """Add one activity row. Decimals and dates in ``detail`` are stored as strings.

    Raises ``LookupError`` for an unknown unit, ``ValueError`` for a blank, multi-line or long
    ``action``, and ``TypeError`` if ``detail`` can't be stored as JSON.
    """
    name = action.strip()
    if not name or len(name) > ACTION_MAX or any(ord(c) < 32 for c in name):
        raise ValueError(f"action must be 1 to {ACTION_MAX} characters on one line")
    if s.get(Unit, unit_id) is None:
        raise LookupError("no such unit")
    clean = _jsonable(dict(detail))
    json.dumps(clean)  # raises TypeError now, not at flush
    s.add(Activity(unit_id=unit_id, actor_user_id=actor_id, action=name, detail=clean))
    s.flush()
