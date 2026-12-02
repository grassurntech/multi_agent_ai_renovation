# ruff: noqa: E402, F811, E501
"""P3RC-FWEB: limits on issues and model batches, as the person sees them (422 pages and
fragments), and the rule that edits and removals still work at the limit.
"""

from typing import Any

import pytest
from sqlalchemy import func, select
from test_p3rc_fweb_support import (  # noqa: F401  (fixtures are used by name)
    Env,
    _fast_hash,
    _pin_today,
    env,
    env_factory,
    jpeg,
)

from reno_agents.db.models import Issue, Job, Media, Unit
from reno_agents.services.assessment import MAX_ISSUE_ROWS_PER_UNIT, MAX_ISSUES_PER_UNIT

FORM = {
    "room": "Kitchen",
    "category": "paint",
    "description": "Peeling paint above the sink",
    "severity": "minor",
    "confirmed_quantity": "",
    "quantity_unit": "",
}


def _unit(env: Env, stage: str = "assessed", pm_user_id: str | None = None) -> str:
    with env.factory() as s:
        unit = Unit(code="LIM-1", label="Limits", stage=stage, pm_user_id=pm_user_id)
        s.add(unit)
        s.commit()
        return unit.id


def _fill(env: Env, unit_id: str, live: int, removed: int = 0) -> list[str]:
    with env.factory() as s:
        rows = [
            Issue(
                unit_id=unit_id, room="Kitchen", category="paint", description=f"issue {i}",
                severity="minor", confidence=0.9, source="assessor", removed=i >= live,
            )
            for i in range(live + removed)
        ]  # fmt: skip
        s.add_all(rows)
        s.commit()
        return [r.id for r in rows]


def _no_leak(text: str) -> None:
    low = text.lower()
    for bad in ("traceback", "sqlalchemy", ".sqlite", "/var/folders", "select ", "insert into"):
        assert bad not in low, bad


def _live(env: Env, unit_id: str) -> int:
    with env.factory() as s:
        return (
            s.scalar(
                select(func.count())
                .select_from(Issue)
                .where(Issue.unit_id == unit_id, Issue.removed.is_(False))
            )
            or 0
        )


# --- issues ----------------------------------------------------------------------------------------


def test_adding_the_201st_issue_is_a_422_that_says_what_to_do(env: Env) -> None:
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env)
    ids = _fill(env, unit_id, MAX_ISSUES_PER_UNIT)
    plain = fi.post(f"/units/{unit_id}/issues/add", FORM)
    htmx = fi.post(f"/units/{unit_id}/issues/add", FORM, headers={"HX-Request": "true"})
    for resp in (plain, htmx):
        assert resp.status_code == 422, resp.text[:300]
        assert f"{MAX_ISSUES_PER_UNIT} issues" in resp.text
        assert "remove issues that no longer apply" in resp.text
        _no_leak(resp.text)
    assert _live(env, unit_id) == MAX_ISSUES_PER_UNIT
    # one removal makes room for exactly one more; an edit was never blocked
    assert fi.post(f"/units/{unit_id}/issues/{ids[0]}/remove").status_code == 303
    assert (
        fi.post(f"/units/{unit_id}/issues/{ids[1]}/edit", {"description": "edited"}).status_code
        == 303
    )
    assert fi.post(f"/units/{unit_id}/issues/add", FORM).status_code == 303
    assert fi.post(f"/units/{unit_id}/issues/add", FORM).status_code == 422
    assert _live(env, unit_id) == MAX_ISSUES_PER_UNIT
    assert env.bad == []


def test_the_issue_page_still_renders_at_the_limit(env: Env) -> None:
    pm, _ = env.signed_in("pm")
    unit_id = _unit(env)
    _fill(env, unit_id, MAX_ISSUES_PER_UNIT)
    page = pm.get(f"/units/{unit_id}/issues")
    assert page.status_code == 200
    assert page.text.count("issue-card") >= 1 or "issue " in page.text
    assert env.bad == []


def test_removed_rows_count_toward_the_row_cap_and_the_message_is_understandable(env: Env) -> None:
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env)
    _fill(env, unit_id, 10, MAX_ISSUE_ROWS_PER_UNIT - 10)
    resp = fi.post(f"/units/{unit_id}/issues/add", FORM)
    assert resp.status_code == 422
    assert "too many issue records" in resp.text
    _no_leak(resp.text)
    assert _live(env, unit_id) == 10


@pytest.mark.parametrize(
    "field, value",
    [
        ("room", ""),
        ("description", ""),
        ("description", "x" * 501),
        ("description", "x" * 2001),
        ("category", "not-a-category"),
        ("severity", "catastrophic"),
        ("severity", ""),
        ("confirmed_quantity", "-1"),
        ("confirmed_quantity", "1e400"),
        ("confirmed_quantity", "NaN"),
        ("confirmed_quantity", "1000001"),
        ("quantity_unit", "parsecs"),
    ],
)
def test_bad_issue_form_values_are_422_not_500(env: Env, field: str, value: str) -> None:
    pm, _ = env.signed_in("pm")
    unit_id = _unit(env)
    resp = pm.post(f"/units/{unit_id}/issues/add", {**FORM, field: value})
    assert resp.status_code == 422, (resp.status_code, resp.text[:300])
    _no_leak(resp.text)
    assert _live(env, unit_id) == 0
    assert env.bad == []


def test_issue_edit_of_one_unit_via_another_units_url_is_404(env: Env) -> None:
    pm, _ = env.signed_in("pm")
    u1, u2 = _unit(env), None
    with env.factory() as s:
        other = Unit(code="LIM-2", label="Other", stage="assessed")
        s.add(other)
        s.commit()
        u2 = other.id
    ids = _fill(env, u2, 1)
    assert pm.post(f"/units/{u1}/issues/{ids[0]}/edit", {"description": "x"}).status_code == 404
    assert pm.post(f"/units/{u1}/issues/{ids[0]}/remove").status_code == 404


@pytest.mark.parametrize(
    "stage",
    ["awaiting_am_approval", "approved", "in_progress", "complete", "qa_review", "ready_to_lease"],
)
def test_issues_cannot_be_added_after_the_plan_is_in_review(env: Env, stage: str) -> None:
    pm, _ = env.signed_in("pm")
    unit_id = _unit(env, stage)
    resp = pm.post(f"/units/{unit_id}/issues/add", FORM)
    assert resp.status_code in (409, 422), (stage, resp.status_code)
    assert _live(env, unit_id) == 0
    assert env.bad == []


# --- the batch limit on "assess" -------------------------------------------------------------------


def test_assess_over_the_batch_limit_is_422_now_and_queues_nothing(env_factory: Any) -> None:
    env: Env = env_factory(max_batches_per_run=1, batch_max_items=2)
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env, "draft")
    with env.factory() as s:
        for i in range(3):
            s.add(
                Media(
                    unit_id=unit_id, phase="before", room="Kitchen", kind="photo",
                    mime="image/jpeg", storage_key=f"{unit_id}/{i}", sha256=f"{i}" * 64, bytes=10,
                )
            )  # fmt: skip
        s.commit()
    for headers in ({}, {"HX-Request": "true"}):
        resp = fi.post(f"/units/{unit_id}/assess", headers=headers)
        assert resp.status_code == 422, resp.text[:300]
        assert "model batches" in resp.text
        _no_leak(resp.text)
    with env.factory() as s:
        assert s.scalar(select(func.count()).select_from(Job)) == 0
    assert env.bad == []


@pytest.mark.xfail(
    strict=True,
    reason="P3RC-FWEB-4: the 422 for a field inspector names RENO_MAX_BATCHES_PER_RUN, an environment variable only an operator can change",
)
def test_assess_message_does_not_ask_a_field_inspector_to_edit_an_environment_variable(
    env_factory: Any,
) -> None:
    """The refusal names ``RENO_MAX_BATCHES_PER_RUN`` to a field inspector, who cannot set it."""
    env: Env = env_factory(max_batches_per_run=1, batch_max_items=2)
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env, "draft")
    with env.factory() as s:
        for i in range(3):
            s.add(
                Media(
                    unit_id=unit_id, phase="before", room="Kitchen", kind="photo",
                    mime="image/jpeg", storage_key=f"{unit_id}/{i}", sha256=f"{i}" * 64, bytes=10,
                )
            )  # fmt: skip
        s.commit()
    resp = fi.post(f"/units/{unit_id}/assess")
    assert resp.status_code == 422
    assert "RENO_" not in resp.text


def test_assess_with_no_before_media_is_422_plain(env: Env) -> None:
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env, "draft")
    resp = fi.post(f"/units/{unit_id}/assess")
    assert resp.status_code == 422
    assert "before" in resp.text.lower()
    # an after photo does not count
    assert fi.upload(unit_id, "after", [("Kitchen", "a.jpg", jpeg(1))]).status_code == 200
    assert fi.post(f"/units/{unit_id}/assess").status_code == 422


def test_assess_in_the_wrong_stage_is_409(env: Env) -> None:
    pm, _ = env.signed_in("pm")
    unit_id = _unit(env, "planned")
    assert pm.post(f"/units/{unit_id}/assess").status_code == 409


# --- the two batch estimates must agree ------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="P3RC-FWEB-3: the upload gate counts batches with media.adapter.batches, QA plans with qa_review._plan_batches: 39 before + 1 after in one room is 2 vs 3 batches",
)
def test_the_upload_gate_and_the_qa_planner_agree_on_how_many_batches_a_unit_needs() -> None:
    """The upload gate refuses the file that would make a unit "unrunnable" using
    ``media.adapter.batches``; the QA run then plans with ``qa_review._plan_batches`` and refuses
    over the same limit. If QA needs more than the gate counted, a unit passes every upload and
    only fails once the PM has completed the work (P3RC-FWEB-3)."""
    from datetime import UTC, datetime
    from types import SimpleNamespace as NS

    from reno_agents.config import Settings
    from reno_agents.media.adapter import batches
    from reno_agents.services import qa_review

    settings = Settings()
    mb = 1024 * 1024
    media = []
    for i in range(40):  # one room: 39 before photos and 1 after photo
        m = Media(room="Kitchen", bytes=100_000, phase="before" if i < 39 else "after")
        m.id, m.created_at = f"m{i}", datetime.now(UTC)
        media.append(m)
    gate = len(
        batches(media, max_items=settings.batch_max_items, max_bytes=settings.batch_max_mb * mb)
    )
    rec = NS(
        lines=[NS(id="l", room="Kitchen", issue_id="i")],
        issues=[NS(id="i", room="Kitchen")],
        before=media[:39],
        after=media[39:],
        line_room=lambda line: line.room,
    )
    planned = len(qa_review._plan_batches(rec, media, {m.id: 100_000 for m in media}, settings))
    assert planned <= gate, f"upload gate counted {gate} batches, QA needs {planned}"
