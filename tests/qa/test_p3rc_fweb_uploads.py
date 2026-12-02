# ruff: noqa: E402, F811, E501
"""P3RC-FWEB: uploads over HTTP on a SQLite file database: duplicates, retries, per-phase limits,
the stage rule (a unit that passed QA is closed), the ``qa_review`` evidence flow, error pages.
"""

import re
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

from reno_agents.db.models import Job, Media, Unit
from reno_agents.domain.enums import Stage

STAGES = [s.value for s in Stage]


def _unit(env: Env, stage: str = "draft", code: str = "UP-1", pm_user_id: str | None = None) -> str:
    with env.factory() as s:
        unit = Unit(code=code, label=f"Unit {code}", stage=stage, pm_user_id=pm_user_id)
        s.add(unit)
        s.commit()
        return unit.id


def _count(env: Env, unit_id: str, phase: str | None = None) -> int:
    with env.factory() as s:
        q = select(func.count()).select_from(Media).where(Media.unit_id == unit_id)
        if phase:
            q = q.where(Media.phase == phase)
        return s.scalar(q) or 0


def _no_leak(text: str) -> None:
    low = text.lower()
    for bad in (
        "traceback",
        "sqlalchemy",
        ".sqlite",
        "/tmp/",
        "/var/folders",
        "reno-upload",
        'File "',
    ):
        assert bad.lower() not in low, bad


# --- the stage rule --------------------------------------------------------------------------------


@pytest.mark.parametrize("stage", STAGES)
def test_every_stage_but_ready_to_lease_takes_uploads(env: Env, stage: str) -> None:
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env, stage)
    resp = fi.upload(unit_id, "after", [("Kitchen", "k.jpg", jpeg(1))])
    if stage == "ready_to_lease":
        assert resp.status_code == 409
        assert _count(env, unit_id) == 0
    else:
        assert resp.status_code == 200, resp.text[:300]
        assert _count(env, unit_id) == 1
    assert env.bad == []


def test_a_unit_that_passed_qa_refuses_the_upload_in_plain_words(env: Env) -> None:
    fi, _ = env.signed_in("field_inspector")
    pm, _ = env.signed_in("pm")
    unit_id = _unit(env, "ready_to_lease")
    for who in (fi, pm):
        for htmx in (False, True):
            resp = who.upload(unit_id, "after", [("Kitchen", "k.jpg", jpeg(2))], htmx=htmx)
            assert resp.status_code == 409, resp.text[:300]
            assert "QA has already passed for this unit" in resp.text
            _no_leak(resp.text)
    assert _count(env, unit_id) == 0
    assert env.bad == []


def test_the_upload_page_of_a_passed_unit_says_so_and_offers_no_form(env: Env) -> None:
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env, "ready_to_lease", code="DONE-1")
    page = fi.get(f"/upload?unit_id={unit_id}")
    assert page.status_code == 200
    assert "QA has already passed for this unit" in page.text
    assert 'id="upload-form"' not in page.text
    assert "upload.js" not in page.text
    assert 'type="file"' not in page.text
    # the open unit still gets its form and script
    open_id = _unit(env, "complete", code="OPEN-1")
    page = fi.get(f"/upload?unit_id={open_id}")
    assert 'id="upload-form"' in page.text and "upload.js" in page.text


def test_the_closed_unit_check_runs_before_the_body_is_read(env: Env) -> None:
    """A 5 MB body for a passed unit: refused at once, nothing written, no temp file left."""
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env, "ready_to_lease")
    resp = fi.upload(unit_id, "before", [("Kitchen", "big.jpg", b"\xff\xd8" + b"0" * 5_000_000)])
    assert resp.status_code == 409
    assert _count(env, unit_id) == 0


@pytest.mark.xfail(
    strict=True,
    reason="P3RC-FWEB-1: a later file of one batch is stored after QA passed: _persist reads the unit's stage from the session identity map, which is not refreshed after the first file's commit",
)
def test_a_second_file_in_one_request_is_refused_when_qa_passes_between_the_files(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch started before the pass: the unit becomes ready_to_lease while it is being stored.
    Nothing may be added to the closed record after the pass (the leasing page shows it at once)."""
    from reno_agents.web.routes import uploads

    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env, "qa_review")
    real = uploads.ingest_path
    calls: list[int] = []

    def flip_before_the_second(*a: Any, **k: Any) -> Any:
        calls.append(1)
        if len(calls) == 2:
            with env.factory() as other:
                other.get(Unit, unit_id).stage = "ready_to_lease"  # type: ignore[union-attr]
                other.commit()
        return real(*a, **k)

    monkeypatch.setattr(uploads, "ingest_path", flip_before_the_second)
    resp = fi.upload(
        unit_id, "after", [("Kitchen", "a.jpg", jpeg(11)), ("Bath 1", "b.jpg", jpeg(12))]
    )
    assert resp.status_code == 200
    assert _count(env, unit_id) == 1, "a file was stored after QA passed"


# --- duplicates and retries ------------------------------------------------------------------------


def test_a_retried_file_is_a_duplicate_not_a_second_copy(env: Env) -> None:
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env)
    data = jpeg(3)
    first = fi.upload(unit_id, "before", [("Kitchen", "k.jpg", data)], htmx=True)
    assert "Stored" in first.text
    again = fi.upload(unit_id, "before", [("Kitchen", "k.jpg", data)], htmx=True)
    assert again.status_code == 200
    assert "Already uploaded" in again.text and "Stored" not in again.text
    assert _count(env, unit_id) == 1
    # the same bytes in another phase are a different record
    other = fi.upload(unit_id, "after", [("Kitchen", "k.jpg", data)], htmx=True)
    assert "Stored" in other.text
    assert _count(env, unit_id) == 2


def test_a_batch_with_a_duplicate_a_bad_file_and_a_good_one(env: Env) -> None:
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env)
    fi.upload(unit_id, "before", [("Kitchen", "a.jpg", jpeg(4))])
    resp = fi.upload(
        unit_id,
        "before",
        [
            ("Kitchen", "a.jpg", jpeg(4)),
            ("Kitchen", "notes.txt", b"not a picture at all"),
            ("Bath 1", "c.jpg", jpeg(5)),
        ],
        htmx=True,
    )
    assert resp.status_code == 200
    assert "Already uploaded" in resp.text and "Stored" in resp.text
    assert "notes.txt" in resp.text
    _no_leak(resp.text)
    assert _count(env, unit_id) == 2
    assert env.bad == []


def test_the_same_file_sent_twice_at_once_is_stored_once(env: Env) -> None:
    from test_p3rc_fweb_support import race

    fi1, _ = env.signed_in("field_inspector")
    fi2, _ = env.signed_in("field_inspector")
    unit_id = _unit(env)
    t1, t2 = fi1.token(), fi2.token()
    data = jpeg(6)
    results = race(
        [
            lambda: fi1.upload(unit_id, "before", [("Kitchen", "k.jpg", data)], token=t1),
            lambda: fi2.upload(unit_id, "before", [("Kitchen", "k.jpg", data)], token=t2),
        ]
    )
    for r in results:
        assert not isinstance(r, BaseException), r
        assert r.status_code in (200, 409, 422), (r.status_code, r.text[:300])
    assert _count(env, unit_id) == 1, "two copies of one file"
    assert env.bad == []


# --- limits ----------------------------------------------------------------------------------------


def test_a_phase_takes_no_new_file_past_its_limit_but_still_takes_a_resend(
    env_factory: Any,
) -> None:
    env: Env = env_factory(max_media_per_unit_phase=3)
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env)
    for i in range(3):
        assert (
            fi.upload(unit_id, "before", [("Kitchen", f"{i}.jpg", jpeg(20 + i))]).status_code == 200
        )
    over = fi.upload(unit_id, "before", [("Kitchen", "x.jpg", jpeg(99))], htmx=True)
    assert over.status_code == 422
    assert "3 before files" in over.text and "ask an admin" in over.text
    _no_leak(over.text)
    # a retry of a file that arrived is a duplicate (200), not a refusal
    again = fi.upload(unit_id, "before", [("Kitchen", "0.jpg", jpeg(20))], htmx=True)
    assert again.status_code == 200 and "Already uploaded" in again.text
    # another phase has its own count
    assert fi.upload(unit_id, "after", [("Kitchen", "a.jpg", jpeg(98))]).status_code == 200
    assert fi.upload(unit_id, "progress", [("Kitchen", "p.jpg", jpeg(97))]).status_code == 200
    assert _count(env, unit_id, "before") == 3
    assert env.bad == []


def test_the_limit_holds_for_two_files_in_one_request_and_tells_which_was_refused(
    env_factory: Any,
) -> None:
    env: Env = env_factory(max_media_per_unit_phase=2)
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env)
    resp = fi.upload(
        unit_id,
        "before",
        [("Kitchen", f"f{i}.jpg", jpeg(30 + i)) for i in range(4)],
        htmx=True,
    )
    assert resp.status_code == 200  # something arrived
    assert resp.text.count("Stored") == 2
    assert "f2.jpg" in resp.text and "f3.jpg" in resp.text
    assert _count(env, unit_id, "before") == 2


@pytest.mark.xfail(
    strict=True,
    reason="P3RC-FWEB-2: the per-phase media count is read without a lock, so parallel uploads overshoot it (documented as soft)",
)
def test_two_uploads_at_once_cannot_exceed_the_phase_limit(
    env_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Limit 1; two different files arrive together and both pass the count before either is
    written (a barrier in the first step of the intake makes the window certain)."""
    from test_p3rc_fweb_support import race, together

    env: Env = env_factory(max_media_per_unit_phase=1)
    people = [env.signed_in("field_inspector")[0] for _ in range(2)]
    tokens = [p.token() for p in people]
    unit_id = _unit(env)
    together(monkeypatch, "reno_agents.media.intake", "_existing")
    race(
        [
            lambda p=p, t=t, i=i: p.upload(
                unit_id, "before", [("Kitchen", f"r{i}.jpg", jpeg(40 + i))], token=t
            )
            for i, (p, t) in enumerate(zip(people, tokens, strict=True))
        ]
    )
    held = _count(env, unit_id, "before")
    assert held <= 1, f"limit 1, {held} stored: the phase limit is not enforced under concurrency"
    assert env.bad == []


def test_batch_limit_refuses_the_file_that_makes_the_unit_unrunnable(env_factory: Any) -> None:
    env: Env = env_factory(max_batches_per_run=1, batch_max_items=2)
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env)
    assert fi.upload(unit_id, "before", [("Kitchen", "a.jpg", jpeg(50))]).status_code == 200
    assert fi.upload(unit_id, "after", [("Kitchen", "b.jpg", jpeg(51))]).status_code == 200
    over = fi.upload(unit_id, "after", [("Kitchen", "c.jpg", jpeg(52))], htmx=True)
    assert over.status_code == 422
    assert "model batches" in over.text and "use fewer or smaller files" in over.text
    _no_leak(over.text)
    # a progress photo is never sent to a model: no batch limit applies
    assert fi.upload(unit_id, "progress", [("Kitchen", "p.jpg", jpeg(53))]).status_code == 200
    assert env.bad == []


def test_over_the_file_count_of_one_request_is_refused_before_anything_is_stored(
    env_factory: Any,
) -> None:
    env: Env = env_factory(max_items_per_upload=2)
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env)
    resp = fi.upload(unit_id, "before", [("Kitchen", f"{i}.jpg", jpeg(60 + i)) for i in range(3)])
    assert resp.status_code == 422
    _no_leak(resp.text)
    assert _count(env, unit_id) == 0


def test_a_file_over_the_photo_limit_is_413_for_that_file_and_the_writes_still_work(
    env_factory: Any,
) -> None:
    env: Env = env_factory(max_photo_mb=1)
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env)
    big = jpeg(70, size=(64, 48)) + b"\x00" * (1024 * 1024 + 10)
    resp = fi.upload(unit_id, "before", [("Kitchen", "big.jpg", big)], htmx=True)
    assert resp.status_code == 413, resp.text[:300]
    assert "big.jpg" in resp.text
    _no_leak(resp.text)
    assert fi.upload(unit_id, "before", [("Kitchen", "ok.jpg", jpeg(71))]).status_code == 200
    assert _count(env, unit_id) == 1


@pytest.mark.parametrize("phase", [None, "", "bogus", "BEFORE", "before; DROP TABLE media"])
def test_a_missing_or_wrong_phase_is_422_in_plain_words(env: Env, phase: str | None) -> None:
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env)
    resp = fi.upload(unit_id, phase, [("Kitchen", "k.jpg", jpeg(80))])
    assert resp.status_code == 422, resp.text[:300]
    assert "choose a phase" in resp.text
    _no_leak(resp.text)
    assert _count(env, unit_id) == 0


def test_no_file_at_all_is_422(env: Env) -> None:
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env)
    resp = fi.upload(unit_id, "before", [])
    assert resp.status_code == 422 and "No file" in resp.text


def test_a_leasing_or_qa_user_cannot_upload(env: Env) -> None:
    unit_id = _unit(env)
    for role in ("leasing", "qa_reviewer", "asset_manager"):
        b, _ = env.signed_in(role)
        assert b.upload(unit_id, "before", [("Kitchen", "k.jpg", jpeg(81))]).status_code == 403
    assert _count(env, unit_id) == 0


def test_upload_without_a_csrf_token_is_403_and_stores_nothing(env: Env) -> None:
    from test_p3rc_fweb_support import BOUNDARY, multipart

    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env)
    resp = fi.client.post(
        f"/units/{unit_id}/media",
        content=multipart("before", [("Kitchen", "k.jpg", jpeg(82))]),
        headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"},
    )
    assert resp.status_code == 403
    assert _count(env, unit_id) == 0


# --- the qa_review evidence flow -------------------------------------------------------------------


def test_needs_evidence_then_more_after_photos_then_one_rerun(env: Env) -> None:
    """In qa_review a report says "needs evidence": the PM uploads after photos, asks for a re-run.
    Two clicks on "re-run" queue one job; the unit stays in qa_review."""
    from qa_support import seed_qa  # tests/web

    pm, pm_user = env.signed_in("pm")
    qa, _ = env.signed_in("qa_reviewer")
    unit_id = _unit(env, "draft", code="EVID-1", pm_user_id=pm_user.id)
    world = seed_qa(env.factory, unit_id, pm_user_id=pm_user.id)
    with env.factory() as s:
        assert s.get(Unit, unit_id).stage == "qa_review"  # type: ignore[union-attr]
    before = _count(env, unit_id, "after")
    assert pm.upload(unit_id, "after", [("Kitchen", "new.jpg", jpeg(90))]).status_code == 200
    assert _count(env, unit_id, "after") == before + 1

    first = pm.post(f"/units/{unit_id}/qa/rerun")
    second = qa.post(f"/units/{unit_id}/qa/rerun")
    assert first.status_code == 303 and second.status_code == 303, (first.text, second.text)
    with env.factory() as s:
        jobs = list(s.scalars(select(Job).where(Job.unit_id == unit_id, Job.kind == "qa_unit")))
        assert len(jobs) == 1, [j.status for j in jobs]
        assert s.get(Unit, unit_id).stage == "qa_review"  # type: ignore[union-attr]
    # the decide form of the page the reviewer saw before is still bound to the old report
    assert world.report_id
    assert env.bad == []


def test_a_failed_review_sends_the_unit_back_and_after_photos_can_be_added(env: Env) -> None:
    from qa_support import seed_qa  # tests/web

    pm, pm_user = env.signed_in("pm")
    qa, _ = env.signed_in("qa_reviewer")
    unit_id = _unit(env, "draft", code="EVID-2", pm_user_id=pm_user.id)
    world = seed_qa(env.factory, unit_id, pm_user_id=pm_user.id)
    resp = qa.post(
        f"/units/{unit_id}/qa/decide",
        {"report_id": world.report_id, "decision": "fail", "note": "kitchen not finished"},
    )
    assert resp.status_code == 303, resp.text[:400]
    with env.factory() as s:
        assert s.get(Unit, unit_id).stage == "in_progress"  # type: ignore[union-attr]
    page = pm.get(f"/upload?unit_id={unit_id}")
    assert 'id="upload-form"' in page.text
    assert 'value="progress" selected' in page.text or re.search(
        r'<option value="progress"[^>]*selected', page.text
    ), "in_progress should default the phase to progress"
    assert pm.upload(unit_id, "after", [("Kitchen", "redo.jpg", jpeg(91))]).status_code == 200
    # and the passed unit is closed for good
    pass_id = _unit(env, "draft", code="EVID-3", pm_user_id=pm_user.id)
    w2 = seed_qa(env.factory, pass_id, pm_user_id=pm_user.id)
    assert (
        qa.post(
            f"/units/{pass_id}/qa/decide",
            {
                "report_id": w2.report_id,
                "decision": "pass",
                "note": "Dishwasher was never in scope; accepted.",
            },
        ).status_code
        == 303
    )
    assert pm.upload(pass_id, "after", [("Kitchen", "late.jpg", jpeg(92))]).status_code == 409
    assert env.bad == []


@pytest.mark.parametrize(
    "path",
    [
        pytest.param(
            "/units/{id}",
            marks=pytest.mark.xfail(
                strict=True,
                reason="P3RC-FWEB-10: the unit header offers Upload photos on a closed unit",
            ),
        ),
        pytest.param(
            "/units/{id}/issues",
            marks=pytest.mark.xfail(
                strict=True,
                reason="P3RC-FWEB-10: the issue page offers Upload photos on a closed unit",
            ),
        ),
        "/units/{id}/tracking",
    ],
)
def test_a_passed_unit_does_not_offer_an_upload_button(env: Env, path: str) -> None:
    """P3RC-FWEB-10: the unit header says "Upload photos" for a unit whose record is closed; the
    button leads to a page that says no photos can be added."""
    pm, _ = env.signed_in("pm")
    unit_id = _unit(env, "ready_to_lease", code="BTN-1")
    page = pm.get(path.format(id=unit_id))
    if page.status_code != 200:
        pytest.skip(f"{path} is not shown to this unit ({page.status_code})")
    assert f"/upload?unit_id={unit_id}" not in page.text
