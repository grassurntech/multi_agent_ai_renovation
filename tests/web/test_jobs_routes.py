"""Job status and retry routes (Task 9)."""

from collections.abc import Callable

import pytest
from assign_support import seated
from conftest import LoginAs, csrf, login
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.base import utcnow
from reno_agents.db.models import Job, Unit, User

POLL = 'hx-trigger="every 3s"'


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    """Whoever signs in here is on the units that exist at that moment."""
    return seated(login_as, factory)


@pytest.fixture
def unit_id(factory: sessionmaker[Session]) -> str:
    with factory() as s:
        unit = Unit(code="U-JOB-1", label="Job unit", stage="assessed")
        s.add(unit)
        s.commit()
        return unit.id


def _job(
    factory: sessionmaker[Session], unit_id: str | None, *, status: str, kind: str = "assess_unit",
    error: str | None = None,
) -> str:  # fmt: skip
    with factory() as s:
        job = Job(kind=kind, unit_id=unit_id, status=status, error=error, payload={"actor_id": "x"})
        if status in ("done", "failed"):
            job.finished_at = utcnow()
        s.add(job)
        s.commit()
        return job.id


def _set_pm(factory: sessionmaker[Session], unit_id: str, user_id: str) -> None:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        unit.pm_user_id = user_id
        s.commit()


def test_job_status_polling_stops_when_done(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], unit_id: str
) -> None:
    login_as("pm")
    job_id = _job(factory, unit_id, status="queued")
    queued = client.get(f"/units/{unit_id}/_jobs")
    assert queued.status_code == 200
    assert POLL in queued.text and f"/units/{unit_id}/_jobs" in queued.text
    assert "Waiting" in queued.text
    with factory() as s:
        job = s.get(Job, job_id)
        assert job is not None
        job.status = "running"
        s.commit()
    running = client.get(f"/units/{unit_id}/_jobs")
    assert POLL in running.text and "Running" in running.text
    with factory() as s:
        job = s.get(Job, job_id)
        assert job is not None
        job.status = "done"
        s.commit()
    done = client.get(f"/units/{unit_id}/_jobs")
    assert POLL not in done.text and "hx-get" not in done.text  # the poll ends here
    assert "Finished" in done.text


def test_status_with_no_jobs_does_not_poll(
    client: TestClient, login_as: LoginAs, unit_id: str
) -> None:
    login_as("pm")
    page = client.get(f"/units/{unit_id}/_jobs")
    assert page.status_code == 200 and POLL not in page.text


def test_job_status_is_per_unit(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], unit_id: str
) -> None:
    with factory() as s:
        other = Unit(code="U-JOB-2", label="Other")
        s.add(other)
        s.commit()
        other_id = other.id
    _job(factory, other_id, status="queued")
    login_as("pm")
    assert POLL not in client.get(f"/units/{unit_id}/_jobs").text
    assert client.get("/units/nope/_jobs").status_code == 404


def test_error_text_is_shown_to_admins_only(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], unit_id: str
) -> None:
    _job(factory, unit_id, status="failed", error="ValueError: secret path /srv/x <b>boom</b>")
    login_as("pm")
    pm_view = client.get(f"/units/{unit_id}/_jobs").text
    assert "Failed" in pm_view and "secret path" not in pm_view
    with TestClient(client.app, follow_redirects=False) as admin:
        login_as("admin", on=admin)
        view = admin.get(f"/units/{unit_id}/_jobs").text
        assert "secret path" in view
        assert "<b>boom</b>" not in view and "&lt;b&gt;boom" in view


def test_admin_lists_failed_jobs_with_their_error(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], unit_id: str
) -> None:
    _job(factory, unit_id, status="failed", error="RuntimeError: broke")
    _job(factory, None, status="failed", kind="daily_run", error="SmtpError: down")
    _job(factory, unit_id, status="done", kind="plan_unit")
    login_as("admin")
    page = client.get("/jobs?status=failed")
    assert page.status_code == 200
    assert "RuntimeError: broke" in page.text and "SmtpError: down" in page.text
    assert "Planner" not in page.text
    assert "U-JOB-1" in page.text
    default = client.get("/jobs")
    assert default.status_code == 200 and "RuntimeError: broke" in default.text
    done = client.get("/jobs?status=done")
    assert "Planner" in done.text and "RuntimeError" not in done.text


def test_jobs_list_rejects_an_unknown_status(client: TestClient, login_as: LoginAs) -> None:
    login_as("admin")
    assert client.get("/jobs?status=whatever").status_code == 422


def test_a_failed_job_that_was_retried_leaves_the_failed_list(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], unit_id: str
) -> None:
    old = _job(factory, unit_id, status="failed", error="Old failure")
    login_as("admin")
    assert "Old failure" in client.get("/jobs?status=failed").text
    resp = client.post(f"/jobs/{old}/retry", data={"csrf_token": csrf(client)})
    assert resp.status_code == 303
    assert "Old failure" not in client.get("/jobs?status=failed").text


def test_failed_job_retry_requires_role(
    client: TestClient,
    login_as: LoginAs,
    make_user: Callable[..., User],
    factory: sessionmaker[Session],
    unit_id: str,
) -> None:
    job_id = _job(factory, unit_id, status="failed")
    path = f"/jobs/{job_id}/retry"
    owner_pm = make_user("pm")
    _set_pm(factory, unit_id, owner_pm.id)
    # Another PM can't see the unit; its inspector can, but a retry is not theirs.
    login_as("pm")
    assert client.post(path, data={"csrf_token": csrf(client)}).status_code == 404
    with TestClient(client.app, follow_redirects=False) as inspector:
        login_as("field_inspector", on=inspector)
        assert inspector.post(path, data={"csrf_token": csrf(inspector)}).status_code == 403
    with factory() as s:
        assert len(s.scalars(select(Job)).all()) == 1  # nothing was queued
    # The unit's own PM may.
    with TestClient(client.app, follow_redirects=False) as owner:
        assert login(owner, owner_pm.email) == 303
        resp = owner.post(path, data={"csrf_token": csrf(owner)})
        assert resp.status_code == 303 and resp.headers["location"] == f"/units/{unit_id}"
    with factory() as s:
        jobs = s.scalars(select(Job).order_by(Job.created_at)).all()
        assert [j.status for j in jobs] == ["failed", "queued"]
        assert (jobs[1].kind, jobs[1].unit_id) == ("assess_unit", unit_id)


def test_admin_can_retry_any_job_including_unit_less_ones(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    job_id = _job(factory, None, status="failed", kind="daily_run")
    login_as("admin")
    resp = client.post(f"/jobs/{job_id}/retry", data={"csrf_token": csrf(client)})
    assert resp.status_code == 303 and resp.headers["location"] == "/jobs?status=failed"
    with factory() as s:
        assert [j.status for j in s.scalars(select(Job).order_by(Job.created_at))] == [
            "failed", "queued",
        ]  # fmt: skip


def test_a_pm_cannot_retry_a_job_without_a_unit(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    job_id = _job(factory, None, status="failed", kind="daily_run")
    login_as("pm")
    assert (
        client.post(f"/jobs/{job_id}/retry", data={"csrf_token": csrf(client)}).status_code == 403
    )


@pytest.mark.parametrize("status", ["queued", "running", "done"])
def test_only_a_failed_job_can_be_retried(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], unit_id: str, status: str
) -> None:
    job_id = _job(factory, unit_id, status=status)
    login_as("admin")
    resp = client.post(f"/jobs/{job_id}/retry", data={"csrf_token": csrf(client)})
    assert resp.status_code == 409
    with factory() as s:
        assert len(s.scalars(select(Job)).all()) == 1


def test_retry_twice_makes_one_new_job(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], unit_id: str
) -> None:
    job_id = _job(factory, unit_id, status="failed")
    login_as("admin")
    token = csrf(client)
    client.post(f"/jobs/{job_id}/retry", data={"csrf_token": token})
    client.post(f"/jobs/{job_id}/retry", data={"csrf_token": token})
    with factory() as s:
        assert [j.status for j in s.scalars(select(Job).order_by(Job.created_at))] == [
            "failed", "queued",
        ]  # fmt: skip


def test_retry_unknown_job_is_404_and_never_calls_a_model(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], unit_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    def boom(*a: object, **k: object) -> None:
        raise AssertionError("a request reached a model")

    monkeypatch.setattr("reno_agents.agents.runtime.build_model", boom)
    login_as("admin")
    assert client.post("/jobs/nope/retry", data={"csrf_token": csrf(client)}).status_code == 404
    job_id = _job(factory, unit_id, status="failed")
    assert (
        client.post(f"/jobs/{job_id}/retry", data={"csrf_token": csrf(client)}).status_code == 303
    )


def test_retry_over_htmx_returns_the_status_partial(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], unit_id: str
) -> None:
    job_id = _job(factory, unit_id, status="failed")
    login_as("admin")
    resp = client.post(
        f"/jobs/{job_id}/retry", data={"csrf_token": csrf(client)}, headers={"HX-Request": "true"}
    )
    assert resp.status_code == 200 and POLL in resp.text


def test_only_the_newest_failed_job_of_a_kind_offers_a_retry(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], unit_id: str
) -> None:
    old = _job(factory, unit_id, status="failed")
    login_as("admin")
    assert f"/jobs/{old}/retry" in client.get(f"/units/{unit_id}/_jobs").text
    client.post(f"/jobs/{old}/retry", data={"csrf_token": csrf(client)})
    page = client.get(f"/units/{unit_id}/_jobs").text
    assert f"/jobs/{old}/retry" not in page  # replaced by the queued retry
    assert "Queued" in page and "Failed" in page  # the history still shows it


def test_an_older_failed_job_cannot_be_retried_once_a_newer_one_exists(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], unit_id: str
) -> None:
    old = _job(factory, unit_id, status="failed")
    _job(factory, unit_id, status="failed")  # a newer failure of the same kind
    login_as("admin")
    resp = client.post(f"/jobs/{old}/retry", data={"csrf_token": csrf(client)})
    assert resp.status_code == 409 and "newer job" in resp.text
