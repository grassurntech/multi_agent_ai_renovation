"""P3QA adversarial: IDOR. Unit-scoped ids swapped for another unit's, in the path and in forms.

The attacker holds every role and is the PM of **both** units, so role and PM checks all pass:
the only thing that can stop the request is the unit scoping (``deps.owned``). Expected: 404 with
no trace of the other unit (its canary) and no row changed anywhere.
"""

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_p3qa_aauth_support import (
    ALL_ROLES,
    CANARY_B,
    Env,
    UnitWorld,
    make_env,
    seed_unit,
    sign_in,
    snapshot,
)

from reno_agents import passwords
from reno_agents.db.models import Unit
from reno_agents.web.routes.plan import lines_digest

OWNER_ROLES = tuple(r for r in ALL_ROLES if r != "leasing")


@pytest.fixture(autouse=True)
def _cheap_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**8)


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    yield from make_env(tmp_path)


class Two:
    def __init__(self, env: Env, client: TestClient, a: UnitWorld, b: UnitWorld, token: str):
        self.env, self.client, self.a, self.b, self.token = env, client, a, b, token


@pytest.fixture
def two(env: Env) -> Iterator[Two]:
    client = env.client()
    with client:
        boss = sign_in(env, client, *OWNER_ROLES)
        a = seed_unit(env, "U-A", label="Unit A", pm_user_id=boss.id, canary="CANARY-7f3a-UNIT-A")
        b = seed_unit(env, "U-B", label=f"{CANARY_B} label", pm_user_id=boss.id, canary=CANARY_B)
        page = client.get(f"/units/{a.unit_id}")
        assert page.status_code == 200
        from test_p3qa_aauth_support import extract_csrf

        yield Two(env, client, a, b, extract_csrf(page.text))


def _no_leak(body: bytes) -> None:
    assert CANARY_B.encode() not in body


# --- GET: another unit's id under this unit's path ---------------------------------------------

GetCase = Callable[[UnitWorld, UnitWorld], str]
GET_CASES: dict[str, GetCase] = {
    "media": lambda a, b: f"/units/{a.unit_id}/media/{b.photo_id}",
    "media-video": lambda a, b: f"/units/{a.unit_id}/media/{b.video_id}",
    "thumb": lambda a, b: f"/units/{a.unit_id}/media/{b.photo_id}/thumb",
    "video-thumb": lambda a, b: f"/units/{a.unit_id}/media/{b.video_id}/thumb",
    "frame-own-media-foreign-frame": lambda a, b: (
        f"/units/{a.unit_id}/media/{a.video_id}/frames/{b.frame_id}"
    ),
    "frame-foreign-media-foreign-frame": lambda a, b: (
        f"/units/{a.unit_id}/media/{b.video_id}/frames/{b.frame_id}"
    ),
    "frame-own-frame-under-other-own-media": lambda a, b: (
        f"/units/{a.unit_id}/media/{a.photo_id}/frames/{a.frame_id}"
    ),
    "po": lambda a, b: f"/units/{a.unit_id}/pos/{b.po_id}",
    "po-pdf": lambda a, b: f"/units/{a.unit_id}/pos/{b.po_id}/pdf",
    "qa-pdf": lambda a, b: f"/units/{a.unit_id}/qa/{b.report_id}/pdf",
    "qa-bundle": lambda a, b: f"/units/{a.unit_id}/qa/{b.report_id}/bundle.zip",
}
GET_OWN: dict[str, GetCase] = {
    "media": lambda a, b: f"/units/{a.unit_id}/media/{a.photo_id}",
    "media-video": lambda a, b: f"/units/{a.unit_id}/media/{a.video_id}",
    "thumb": lambda a, b: f"/units/{a.unit_id}/media/{a.photo_id}/thumb",
    "video-thumb": lambda a, b: f"/units/{a.unit_id}/media/{a.video_id}/thumb",
    "frame-own-media-foreign-frame": lambda a, b: (
        f"/units/{a.unit_id}/media/{a.video_id}/frames/{a.frame_id}"
    ),
    "frame-foreign-media-foreign-frame": lambda a, b: (
        f"/units/{a.unit_id}/media/{a.video_id}/frames/{a.frame_id}"
    ),
    "frame-own-frame-under-other-own-media": lambda a, b: (
        f"/units/{a.unit_id}/media/{a.video_id}/frames/{a.frame_id}"
    ),
    "po": lambda a, b: f"/units/{a.unit_id}/pos/{a.po_id}",
    "po-pdf": lambda a, b: f"/units/{a.unit_id}/pos/{a.po_id}/pdf",
    "qa-pdf": lambda a, b: f"/units/{a.unit_id}/qa/{a.report_id}/pdf",
    "qa-bundle": lambda a, b: f"/units/{a.unit_id}/qa/{a.report_id}/bundle.zip",
}


@pytest.mark.parametrize("name", list(GET_CASES))
def test_get_with_another_units_id_is_404_without_leak(two: Two, name: str) -> None:
    own = two.client.get(GET_OWN[name](two.a, two.b))
    assert own.status_code == 200, f"positive control failed: {own.status_code}"
    resp = two.client.get(GET_CASES[name](two.a, two.b))
    assert resp.status_code == 404
    _no_leak(resp.content)


# --- POST: another unit's id in the path or in the form ----------------------------------------

PostCase = Callable[[UnitWorld, UnitWorld], tuple[str, dict[str, str]]]
POST_CASES: dict[str, tuple[PostCase, set[int]]] = {
    "task-status": (
        lambda a, b: (f"/units/{a.unit_id}/tasks/{b.task_id}/status", {"status": "done"}),
        {404},
    ),
    "line-cost": (
        lambda a, b: (
            f"/units/{a.unit_id}/lines/{b.line_id}/cost",
            {"kind": "materials", "amount": "5.00"},
        ),
        {404},
    ),
    "line-installed": (
        lambda a, b: (f"/units/{a.unit_id}/lines/{b.line_id}/installed", {"sku": "SKU-1"}),
        {404},
    ),
    "line-link": (
        lambda a, b: (f"/units/{a.unit_id}/lines/{b.line_id}/link", {"sku": "SKU-1"}),
        {404},
    ),
    "invoice-split-foreign-line": (
        lambda a, b: (
            f"/units/{a.unit_id}/invoices",
            {
                "invoice_ref": "INV-1",
                "kind": "materials",
                "total": "5.00",
                f"split_{b.line_id}": "5.00",
            },
        ),  # fmt: skip
        {404},
    ),
    "invoice-split-own-and-foreign": (
        lambda a, b: (
            f"/units/{a.unit_id}/invoices",
            {
                "invoice_ref": "INV-2",
                "kind": "materials",
                "total": "10.00",
                f"split_{a.line_id}": "5.00",
                f"split_{b.line_id}": "5.00",
            },
        ),  # fmt: skip
        {404},
    ),
    "po-sign": (
        lambda a, b: (f"/units/{a.unit_id}/pos/{b.po_id}/sign", {"expected_delivery": ""}),
        {404},
    ),
    "po-delivery": (
        lambda a, b: (
            f"/units/{a.unit_id}/pos/{b.po_id}/delivery",
            {"expected_delivery": "2026-12-10"},
        ),
        {404},
    ),
    "issue-edit": (
        lambda a, b: (
            f"/units/{a.unit_id}/issues/{b.issue_id}/edit",
            {"description": "overwritten by attacker"},
        ),
        {404},
    ),
    "issue-remove": (lambda a, b: (f"/units/{a.unit_id}/issues/{b.issue_id}/remove", {}), {404}),
    "change-with-foreign-issue": (
        lambda a, b: (
            f"/units/{a.unit_id}/changes",
            {
                "issue_id": b.issue_id,
                "description": "extra",
                "qty": "1",
                "qty_unit": "each",
                "tier": "medium",
                "estimate": "10.00",
            },
        ),  # fmt: skip
        {422},
    ),
}


@pytest.mark.parametrize("name", list(POST_CASES))
def test_post_with_another_units_id_changes_nothing(two: Two, name: str) -> None:
    case, statuses = POST_CASES[name]
    path, data = case(two.a, two.b)
    before = snapshot(two.env.engine)
    resp = two.client.post(path, data={**data, "csrf_token": two.token})
    assert resp.status_code in statuses, resp.text[:300]
    _no_leak(resp.content)
    assert snapshot(two.env.engine) == before


def test_plan_submit_with_another_units_line_is_refused(two: Two) -> None:
    """``include`` naming a line of another unit: refused before the service writes anything."""
    with two.env.factory() as s:
        unit = s.get(Unit, two.a.unit_id)
        assert unit is not None
        unit.stage = "planned"
        s.commit()
    before = snapshot(two.env.engine)
    resp = two.client.post(
        f"/units/{two.a.unit_id}/plan/submit",
        data={
            "stage_seen": "planned",
            "lines_seen": lines_digest([], ""),
            "choices_seen": "x",  # the foreign line is refused before the choices are compared
            "include": two.b.line_id,
            "csrf_token": two.token,
        },
    )
    assert resp.status_code == 422
    _no_leak(resp.content)
    assert snapshot(two.env.engine) == before


def test_qa_decide_with_another_units_report_is_refused(env: Env) -> None:
    """A reviewer (not the PM) on unit A sends unit B's pending report id: nothing is decided."""
    with env.client() as client:
        pm = env.user("pm")
        a = seed_unit(env, "U-QA-A", label="A", stage="qa_review", pm_user_id=pm.id)
        b = seed_unit(env, "U-QA-B", label=CANARY_B, stage="qa_review", pm_user_id=pm.id,
                      canary=CANARY_B)  # fmt: skip
        sign_in(env, client, "qa_reviewer")
        from test_p3qa_aauth_support import extract_csrf

        token = extract_csrf(client.get(f"/units/{a.unit_id}/qa").text)
        before = snapshot(env.engine)
        resp = client.post(
            f"/units/{a.unit_id}/qa/decide",
            data={"report_id": b.report_id, "decision": "pass", "note": "", "csrf_token": token},
        )
        assert resp.status_code == 409
        _no_leak(resp.content)
        assert snapshot(env.engine) == before
        # B's report, decided through B's own path by the same reviewer, still works (control).
        ok = client.post(
            f"/units/{b.unit_id}/qa/decide",
            data={"report_id": b.report_id, "decision": "pass", "note": "", "csrf_token": token},
        )
        assert ok.status_code == 303


def test_job_retry_of_another_pms_unit_is_404(env: Env) -> None:
    """A PM (not admin) retries a failed job of a unit owned by another PM."""
    with env.client() as client:
        owner = env.user("pm")
        b = seed_unit(env, "U-JOB-B", label=CANARY_B, pm_user_id=owner.id, canary=CANARY_B)
        sign_in(env, client, "pm")
        from test_p3qa_aauth_support import csrf

        token = csrf(client)
        before = snapshot(env.engine)
        resp = client.post(f"/jobs/{b.job_id}/retry", data={"csrf_token": token})
        assert resp.status_code == 404
        _no_leak(resp.content)
        assert snapshot(env.engine) == before


# --- malformed and hostile ids -----------------------------------------------------------------

HOSTILE_IDS = [
    "does-not-exist",
    "' OR '1'='1",
    "1;DROP TABLE units--",
    "%2e%2e%2f%2e%2e%2fetc%2fpasswd",
    "..%5c..%5cwindows",
    "%00",
    "x" * 4000,
    "‮reversed",
    "00000000-0000-0000-0000-000000000000",
]


@pytest.mark.parametrize("bad", HOSTILE_IDS, ids=range(len(HOSTILE_IDS)))
@pytest.mark.parametrize(
    "template",
    [
        "/units/{u}",
        "/units/{u}/_budget",
        "/units/{u}/plan",
        "/units/{u}/qa",
        "/units/{u}/tracking",
        "/units/{u}/issues",
        "/units/{u}/_jobs",
        "/units/{a}/media/{bad}",
        "/units/{a}/media/{bad}/thumb",
        "/units/{a}/media/{video}/frames/{bad}",
        "/units/{a}/pos/{bad}",
        "/units/{a}/pos/{bad}/pdf",
        "/units/{a}/qa/{bad}/pdf",
        "/units/{a}/qa/{bad}/bundle.zip",
        "/upload?unit_id={bad}",
    ],
)
def test_hostile_ids_are_404_never_500(two: Two, template: str, bad: str) -> None:
    path = template.format(u=bad, a=two.a.unit_id, video=two.a.video_id, bad=bad)
    resp = two.client.get(path)
    assert resp.status_code in (404, 422), (path, resp.status_code)
    body = resp.text
    assert "Traceback" not in body and "sqlalchemy" not in body.lower()
    _no_leak(resp.content)
