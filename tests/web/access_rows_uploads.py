"""Access-matrix rows for ``web/routes/{new_unit,uploads,issues,jobs}.py`` (Task 9)."""

from collections.abc import Mapping

from access_matrix import Row, World
from sqlalchemy import select

from reno_agents.db.models import Issue, Job, Media, Unit, User

FIELD_OR_PM = frozenset({"field_inspector", "pm"})
UNIT_VIEWERS = frozenset({"field_inspector", "pm", "asset_manager", "qa_reviewer", "admin"})


def _unit(world: World) -> dict[str, str]:
    return {"unit_id": world.unit_id}


def _assessed_with_issue(world: World, user: User | None) -> Mapping[str, str]:
    with world.factory() as s:
        unit = s.get(Unit, world.unit_id)
        assert unit is not None
        unit.stage = "assessed"
        issue = s.scalars(select(Issue).where(Issue.unit_id == world.unit_id)).first()
        if issue is None:
            issue = Issue(
                unit_id=world.unit_id, room="Kitchen", category="paint", description="Scuffed wall",
                severity="minor", confidence=0.9, source="assessor",
            )  # fmt: skip
            s.add(issue)
        s.commit()
        return {"unit_id": world.unit_id, "issue_id": issue.id}


def _assessed(world: World, user: User | None) -> Mapping[str, str]:
    with world.factory() as s:
        unit = s.get(Unit, world.unit_id)
        assert unit is not None
        unit.stage = "assessed"
        s.commit()
    return _unit(world)


def _draft_with_media(world: World, user: User | None) -> Mapping[str, str]:
    with world.factory() as s:
        if not s.scalars(select(Media).where(Media.unit_id == world.unit_id)).first():
            s.add(
                Media(
                    unit_id=world.unit_id, phase="before", room="Kitchen", kind="photo",
                    mime="image/jpeg", storage_key=f"{world.unit_id}/m.jpg", sha256="b" * 64,
                    bytes=1,
                )
            )  # fmt: skip
            s.commit()
    return _unit(world)


def _failed_job(world: World, user: User | None) -> Mapping[str, str]:
    """A failed job on the world unit; a PM is made the unit's PM, so the PM row is allowed."""
    with world.factory() as s:
        unit = s.get(Unit, world.unit_id)
        assert unit is not None
        if user is not None and "pm" in user.roles:
            unit.pm_user_id = user.id
        job = s.scalars(select(Job).where(Job.unit_id == world.unit_id)).first()
        if job is None:
            job = Job(kind="assess_unit", unit_id=world.unit_id, status="failed", payload={})
            s.add(job)
        s.commit()
        return {"job_id": job.id}


ROWS: list[Row] = [
    Row("GET", "/units/new", frozenset({"pm", "admin"}), ok=frozenset({200})),
    Row(
        "POST",
        "/units",
        frozenset({"pm", "admin"}),
        ok=frozenset({303}),
        data={"code": "MATRIX-NEW", "label": "Created by the matrix"},
    ),  # fmt: skip
    Row("GET", "/upload", FIELD_OR_PM, ok=frozenset({200})),
    # The matrix posts a urlencoded body; the route wants multipart, so an allowed role gets 415.
    Row(
        "POST",
        "/units/{unit_id}/media",
        FIELD_OR_PM,
        ok=frozenset({415}),
        params=lambda w, u: _unit(w),
    ),
    Row(
        "POST",
        "/units/{unit_id}/assess",
        FIELD_OR_PM,
        ok=frozenset({303}),
        params=_draft_with_media,
    ),  # fmt: skip
    Row("POST", "/units/{unit_id}/plan", frozenset({"pm"}), ok=frozenset({303}), params=_assessed),
    Row(
        "GET",
        "/units/{unit_id}/issues",
        FIELD_OR_PM,
        ok=frozenset({200}),
        params=_assessed_with_issue,
    ),
    Row(
        "POST",
        "/units/{unit_id}/issues/{issue_id}/edit",
        FIELD_OR_PM,
        ok=frozenset({303}),
        data={"description": "Scuffed wall, repainted"},
        params=_assessed_with_issue,
    ),  # fmt: skip
    Row(
        "POST",
        "/units/{unit_id}/issues/{issue_id}/remove",
        FIELD_OR_PM,
        ok=frozenset({303}),
        data={"reason": "duplicate"},
        params=_assessed_with_issue,
    ),  # fmt: skip
    Row("POST", "/units/{unit_id}/ignore", FIELD_OR_PM, ok=frozenset({303}), params=_assessed),
    Row(
        "POST",
        "/units/{unit_id}/issues/add",
        FIELD_OR_PM,
        ok=frozenset({303}),
        data={
            "room": "Kitchen",
            "category": "paint",
            "description": "Chipped trim",
            "severity": "minor",
        },
        params=_assessed,
    ),  # fmt: skip
    Row(
        "GET",
        "/units/{unit_id}/_jobs",
        UNIT_VIEWERS,
        ok=frozenset({200}),
        params=lambda w, u: _unit(w),
    ),
    Row("GET", "/jobs", frozenset({"admin"}), ok=frozenset({200})),
    Row(
        "POST",
        "/jobs/{job_id}/retry",
        frozenset({"admin", "pm"}),
        ok=frozenset({303}),
        params=_failed_job,
    ),  # fmt: skip
]
