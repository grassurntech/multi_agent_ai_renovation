# ruff: noqa: E501, B023, SIM105, B007  (written by the re-check QA agents; long scenario lines)
"""P3 re-check, core: a person changes the unit while a model run is in flight.

The worker session is lazy (it only reads while the model works), so what the run read before the
call can be out of date when it writes. These tests change the unit from another connection during
the model call and look at what the run then stores.
"""

import threading
import time
from collections.abc import Callable
from decimal import Decimal

import pytest
from p3rc_fcore_support import tint
from sqlalchemy import select
from test_p3rc_fcore_worker_runtime import Rig, _env, rig, settings  # noqa: F401

from reno_agents.db.base import utcnow
from reno_agents.db.models import Issue, Job, ScopeLine, User
from reno_agents.domain.enums import RemovalReason, Severity
from reno_agents.jobs.queue import enqueue
from reno_agents.media.intake import ingest_many
from reno_agents.services.assessment import add_issue, edit_issue, remove_issue
from reno_agents.services.units import create_unit


def _assessed_unit(r: Rig) -> tuple[str, str]:
    with r.web() as s:
        pm = User(email="pm-stale@example.com", display_name="PM", roles=["pm"])
        s.add(pm)
        s.flush()
        unit = create_unit(s, code="STALE-1", label="s", pm_user_id=pm.id)
        ingest_many(
            s, r.store, unit_id=unit.id,
            files=[("a.jpg", tint(1), "Kitchen"), ("b.jpg", tint(2), "Living")],
            phase="before", uploader_id=None, settings=r.settings,
        )  # fmt: skip
        job = enqueue(s, "assess_unit", unit_id=unit.id)
        s.commit()
        uid, pm_id, jid = unit.id, pm.id, job.id
    assert r.wait_job(jid).status == "done"
    return uid, pm_id


def _wait_running(r: Rig, job_id: str) -> None:
    for _ in range(200):
        with r.web() as s:
            j = s.get(Job, job_id)
            assert j is not None
            if j.status == "running":
                return
        time.sleep(0.05)
    raise AssertionError("job never started")


@pytest.mark.xfail(
    strict=True,
    reason="P3RC-FCORE-4: run_planning plans the issues it read before the model call; an issue removed meanwhile is not re-read after the write lock is taken",
)
def test_an_issue_removed_during_the_planner_call_gets_no_scope_line(
    rig: Callable[..., Rig],  # noqa: F811
) -> None:
    r = rig(delay=0.0)
    uid, pm_id = _assessed_unit(r)
    r.llm.delay = 2.0  # now make the planner call slow
    with r.web() as s:
        job = enqueue(s, "plan_unit", unit_id=uid)
        s.commit()
        jid = job.id
    _wait_running(r, jid)
    time.sleep(0.3)
    with r.web() as s:
        victim = s.scalars(
            select(Issue).where(Issue.unit_id == uid, Issue.room == "Kitchen")
        ).first()
        assert victim is not None
        remove_issue(s, victim.id, actor_id=pm_id, reason=RemovalReason.NOT_AN_ISSUE, now=utcnow())
        s.commit()
        victim_id = victim.id
    done = r.wait_job(jid)
    assert done.status == "done", done.error
    with r.web() as s:
        lines = list(s.scalars(select(ScopeLine).where(ScopeLine.unit_id == uid)))
        assert lines
        stale = [ln for ln in lines if ln.issue_id == victim_id]
        assert stale == [], "a scope line was proposed for an issue the person removed meanwhile"


@pytest.mark.xfail(
    strict=True,
    reason="P3RC-FCORE-4: run_planning plans the issues it read before the model call; an issue edited meanwhile is not re-read after the write lock is taken",
)
def test_an_issue_edited_during_the_planner_call_is_planned_with_the_edit(
    rig: Callable[..., Rig],  # noqa: F811
) -> None:
    r = rig(delay=0.0)
    uid, pm_id = _assessed_unit(r)
    r.llm.delay = 2.0
    with r.web() as s:
        job = enqueue(s, "plan_unit", unit_id=uid)
        s.commit()
        jid = job.id
    _wait_running(r, jid)
    time.sleep(0.3)
    with r.web() as s:
        issue = s.scalars(select(Issue).where(Issue.unit_id == uid, Issue.room == "Living")).first()
        assert issue is not None
        edit_issue(
            s, issue.id, actor_id=pm_id, confirmed_quantity=Decimal("77"), quantity_unit="sq_ft"
        )
        s.commit()
        issue_id = issue.id
    done = r.wait_job(jid)
    assert done.status == "done", done.error
    with r.web() as s:
        line = s.scalars(select(ScopeLine).where(ScopeLine.issue_id == issue_id)).first()
        assert line is not None
        assert line.measured_qty == Decimal("77.00") or line.measured_qty == Decimal("77"), (
            "the plan used the quantity from before the person's edit",
            line.measured_qty,
        )


@pytest.mark.xfail(
    strict=True,
    reason="P3RC-FCORE-4: run_planning plans the issues it read before the model call; an issue added meanwhile is not re-read after the write lock is taken",
)
def test_an_issue_added_during_the_planner_call_is_not_silently_left_out(
    rig: Callable[..., Rig],  # noqa: F811
) -> None:
    """The unit moves to ``planned`` when the run ends. An issue added while it ran never got a
    line; the PM sees a planned unit with an issue that no line covers."""
    r = rig(delay=0.0)
    uid, pm_id = _assessed_unit(r)
    r.llm.delay = 2.0
    with r.web() as s:
        job = enqueue(s, "plan_unit", unit_id=uid)
        s.commit()
        jid = job.id
    _wait_running(r, jid)
    time.sleep(0.3)
    with r.web() as s:
        added = add_issue(
            s, uid, actor_id=pm_id, room="Entry", category="hardware", description="loose lock",
            severity=Severity.MAJOR, confirmed_quantity=None, quantity_unit=None, evidence=[],
        )  # fmt: skip
        s.commit()
        added_id = added.id
    done = r.wait_job(jid)
    assert done.status == "done", done.error
    with r.web() as s:
        covered = {
            ln.issue_id for ln in s.scalars(select(ScopeLine).where(ScopeLine.unit_id == uid))
        }
        assert added_id in covered, "an issue added during the run has no scope line"
    assert threading and Decimal
