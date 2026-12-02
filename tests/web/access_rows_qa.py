"""Access-matrix rows for ``web/routes/qa.py`` (Task 13).

Each row's ``params`` hook moves the matrix unit to ``qa_review`` with a pending report (once) and
returns the path values. The decide row posts the report's fixed id in its form. The rerun row
makes the signed-in PM the unit's PM, because the service lets only the unit's own PM (or a QA
reviewer) queue a re-run.
"""

from collections.abc import Mapping

from access_matrix import Row, World
from qa_support import seed_qa

from reno_agents.db.models import QaReport, Unit, User

QA_VIEWERS = frozenset({"qa_reviewer", "pm", "asset_manager"})
QA = frozenset({"qa_reviewer"})
REPORT_ID = "matrix-qa-report"


def _seed(world: World, user: User | None = None) -> Mapping[str, str]:
    with world.factory() as s:
        seeded = s.get(QaReport, REPORT_ID) is not None
    if not seeded:
        seed_qa(world.factory, world.unit_id, report_id=REPORT_ID)
    if user is not None and "pm" in user.roles:
        with world.factory() as s:
            unit = s.get(Unit, world.unit_id)
            assert unit is not None
            unit.pm_user_id = user.id
            s.commit()
    return {"unit_id": world.unit_id, "report_id": REPORT_ID}


def _qa_unit(world: World, user: User | None) -> Mapping[str, str]:
    return _seed(world)


def _as_pm(world: World, user: User | None) -> Mapping[str, str]:
    return _seed(world, user)


ROWS: list[Row] = [
    Row("GET", "/units/{unit_id}/qa", QA_VIEWERS, ok=frozenset({200}), params=_qa_unit),
    Row(
        "POST",
        "/units/{unit_id}/qa/decide",
        QA,
        ok=frozenset({303}),
        data={"report_id": REPORT_ID, "decision": "pass", "note": "matrix note"},
        params=_qa_unit,
    ),
    Row(
        "POST",
        "/units/{unit_id}/qa/rerun",
        frozenset({"qa_reviewer", "pm"}),
        ok=frozenset({303}),
        params=_as_pm,
    ),
    Row(
        "GET",
        "/units/{unit_id}/qa/{report_id}/pdf",
        QA_VIEWERS,
        ok=frozenset({200}),
        params=_qa_unit,
    ),
    Row(
        "GET",
        "/units/{unit_id}/qa/{report_id}/bundle.zip",
        QA_VIEWERS,
        ok=frozenset({200}),
        params=_qa_unit,
    ),
]
