"""Access-matrix rows for ``web/routes/qa.py`` (Task 13).

Each row's ``params`` hook moves the matrix unit to ``qa_review`` with a pending report (once) and
returns the path values. The decide row posts the report's fixed id in its form.
"""

from collections.abc import Mapping

from access_matrix import Row, World
from qa_support import seed_qa

from reno_agents.db.models import QaReport, User

QA_VIEWERS = frozenset({"qa_reviewer", "pm", "asset_manager"})
QA = frozenset({"qa_reviewer"})
REPORT_ID = "matrix-qa-report"


def _qa_unit(world: World, user: User | None) -> Mapping[str, str]:
    with world.factory() as s:
        seeded = s.get(QaReport, REPORT_ID) is not None
    if not seeded:
        seed_qa(world.factory, world.unit_id, report_id=REPORT_ID)
    return {"unit_id": world.unit_id, "report_id": REPORT_ID}


ROWS: list[Row] = [
    Row(
        "GET",
        "/units/{unit_id}/qa",
        QA_VIEWERS | {"admin"},
        ok=frozenset({200}),
        params=_qa_unit,
    ),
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
        params=_qa_unit,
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
