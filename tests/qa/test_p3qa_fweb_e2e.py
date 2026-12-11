"""P3QA-FWEB: one unit from draft to ready_to_lease, every human step over HTTP (TestClient).

Independent of ``tests/e2e``: a migrated SQLite file, the first admin made with ``reno-admin``,
every other user made on ``/admin/users``, every human action a POST with the session's CSRF token
as the right role. Model work only ever runs inside ``worker.run_once``; ``build_model`` raises if
anything else asks for a model. Every response must carry the security headers.
"""

import importlib.util
import io
import json
import re
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fakes import FakeLlm
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents import passwords
from reno_agents.agents import assessor as assessor_agent
from reno_agents.agents import coordinator as coordinator_agent
from reno_agents.agents import planner as planner_agent
from reno_agents.agents import qa as qa_agent
from reno_agents.config import Settings
from reno_agents.db.base import make_session_factory
from reno_agents.db.models import (
    Issue,
    Job,
    PurchaseOrder,
    QaReport,
    ScopeLine,
    StageEvent,
    Task,
    Unit,
    User,
)
from reno_agents.jobs import worker
from reno_agents.media.store import LocalMediaStore
from reno_agents.notify.base import MemoryNotifier
from reno_agents.reference import load_reference
from reno_agents.timeutil import local_today
from reno_agents.web import cli as admin_cli
from reno_agents.web.app import create_app
from reno_agents.web.security import SECURITY_HEADERS

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
PASSWORD = "qa-only password 123"
BOUNDARY = "p3qa-fweb-boundary"
HOSTILE_LINE = '=HYPERLINK("http://example.com","x")'
SUBFLOOR_ESTIMATE = "16000.00"  # alone puts the scope over the 15,000 threshold

EXPECTED_EVENTS = [
    ("draft", "assessor_run", "assessed"),
    ("assessed", "planner_run", "planned"),
    ("planned", "scope_submitted", "awaiting_am_approval"),
    ("awaiting_am_approval", "am_approved", "approved"),
    ("approved", "first_po_signed", "in_progress"),
    ("in_progress", "work_completed", "complete"),
    ("complete", "qa_run", "qa_review"),
    ("qa_review", "qa_passed", "ready_to_lease"),
]


def _load(name: str) -> ModuleType:
    """A helper module from ``tests/web`` (not on ``sys.path`` when only tests/qa runs)."""
    path = REPO / "tests" / "web" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_p3qa_fweb_{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pdf_text = _load("pdf_text").pdf_text


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**8)


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url=f"sqlite:///{tmp_path / 'reno.sqlite3'}",
        media_root=tmp_path / "media",
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
        secret_key="qa-secret-key-for-signing-cookies-only-000",  # type: ignore[arg-type]
        assessor_model="gemini-assessor-test",
        planner_model="gemini-planner-test",
        coordinator_model="gemini-coordinator-test",
        qa_model="gemini-qa-test",
    )


@pytest.fixture
def engine(settings: Settings) -> Iterator[Engine]:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", settings.database_url)
    command.upgrade(cfg, "head")
    eng = worker.make_worker_engine(settings.database_url)
    yield eng
    eng.dispose()


@dataclass
class Models:
    """One FakeLlm per agent. ``build_model`` raises unless the worker is running a job."""

    fakes: dict[str, FakeLlm] = field(default_factory=dict)
    in_worker: bool = False
    refused: list[str] = field(default_factory=list)

    def answer(self, agent: str, *responses: object) -> None:
        self.fakes[agent].responses.extend(
            r if isinstance(r, str) else json.dumps(r) for r in responses
        )


@pytest.fixture
def models(monkeypatch: pytest.MonkeyPatch) -> Models:
    out = Models()
    for name, module in (
        ("assessor", assessor_agent),
        ("planner", planner_agent),
        ("coordinator", coordinator_agent),
        ("qa", qa_agent),
    ):
        fake = FakeLlm([])
        out.fakes[name] = fake

        def build(_model: str, fake: FakeLlm = fake, name: str = name) -> FakeLlm:
            if not out.in_worker:
                out.refused.append(name)
                raise AssertionError(f"a request asked for the {name} model")
            return fake

        monkeypatch.setattr(module, "build_model", build)
    return out


def _photo(colour: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), colour).save(buf, format="JPEG")
    return buf.getvalue()


def _multipart(phase: str, files: list[tuple[str, str, bytes]]) -> bytes:
    """``phase`` then, per file, its room field and the file part (room applies to what follows)."""
    out = [
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="phase"\r\n\r\n{phase}\r\n'.encode()
    ]
    for room, name, data in files:
        room_field = f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="room"\r\n\r\n'
        out.append(f"{room_field}{room}\r\n".encode())
        out.append(
            (
                f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; '
                f'filename="{name}"\r\nContent-Type: application/octet-stream\r\n\r\n'
            ).encode()
            + data
            + b"\r\n"
        )
    out.append(f"--{BOUNDARY}--\r\n".encode())
    return b"".join(out)


_META = re.compile(r'<meta name="csrf-token" content="([^"]+)"')


class Browser:
    """One signed-in person: a TestClient that checks the security headers on every response."""

    def __init__(self, app: Any, header_failures: list[str]) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.__enter__()
        self.failures = header_failures

        def check(resp: Any) -> None:
            for name, value in SECURITY_HEADERS.items():
                if resp.headers.get(name) != value:
                    self.failures.append(f"{resp.request.method} {resp.request.url.path} {name}")

        self.client.event_hooks = {"request": [], "response": [check]}

    def close(self) -> None:
        self.client.__exit__(None, None, None)

    def token(self) -> str:
        resp = self.client.get("/login")
        match = _META.search(resp.text)
        assert match
        return match.group(1)

    def login(self, email: str) -> None:
        resp = self.client.post(
            "/login", data={"email": email, "password": PASSWORD, "csrf_token": self.token()}
        )
        assert resp.status_code == 303, resp.text[:300]

    def get(self, path: str) -> Any:
        return self.client.get(path)

    def post(self, path: str, data: dict[str, Any] | list[tuple[str, str]] | None = None) -> Any:
        token = self.token()
        if isinstance(data, list):
            return self.client.post(
                path,
                content="&".join(
                    f"{k}={v}"
                    for k, v in [*[(k, _q(v)) for k, v in data], ("csrf_token", _q(token))]
                ),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        return self.client.post(path, data={**(data or {}), "csrf_token": token})

    def upload(self, unit_id: str, phase: str, files: list[tuple[str, str, bytes]]) -> Any:
        return self.client.post(
            f"/units/{unit_id}/media",
            content=_multipart(phase, files),
            headers={
                "Content-Type": f"multipart/form-data; boundary={BOUNDARY}",
                "X-CSRF-Token": self.token(),
            },
        )


def _q(value: str) -> str:
    from urllib.parse import quote_plus

    return quote_plus(value)


@contextmanager
def _worker_running(models: Models) -> Iterator[None]:
    models.in_worker = True
    try:
        yield
    finally:
        models.in_worker = False


def _drain(factory: sessionmaker[Session], ctx: worker.WorkerContext, models: Models) -> list[Job]:
    with _worker_running(models):
        for _ in range(10):
            if not worker.run_once(factory, ctx, "p3qa-worker"):
                break
    with factory() as s:
        return list(s.scalars(select(Job).order_by(Job.created_at)))


def _stage(factory: sessionmaker[Session], unit_id: str) -> str:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        return unit.stage


def test_unit_lifecycle_over_http(
    settings: Settings,
    engine: Engine,
    models: Models,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker.load_handlers()
    factory = make_session_factory(engine)
    store = LocalMediaStore(settings.media_root)
    app = create_app(settings, factory, store)
    notifier = MemoryNotifier()
    ctx = worker.WorkerContext(
        settings=settings,
        store=store,
        ref=load_reference(settings),
        notifier=notifier,
        today=lambda: local_today(settings),
    )
    header_failures: list[str] = []
    browsers: list[Browser] = []

    def browser(email: str) -> Browser:
        b = Browser(app, header_failures)
        browsers.append(b)
        b.login(email)
        return b

    try:
        # 1. The first admin comes from reno-admin; the admin creates everyone else on the web.
        monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\n"))
        assert (
            admin_cli.main(
                [
                    "create-admin",
                    "--email",
                    "Admin@Example.com",
                    "--name",
                    "Admin",
                    "--password-stdin",
                ],
                settings=settings,
            )
            == 0
        )
        admin = browser("admin@example.com")
        people = {
            "pm": ["pm"],
            "am": ["asset_manager"],
            "qa": ["qa_reviewer"],
            "fi": ["field_inspector"],
            "lease": ["leasing"],
        }
        for who, roles in people.items():
            resp = admin.post(
                "/admin/users",
                [
                    ("email", f"{who}@example.com"),
                    ("display_name", who.upper()),
                    ("password", PASSWORD),
                    *[("roles", r) for r in roles],
                ],
            )
            assert resp.status_code == 303, resp.text[:400]
        assert "pm@example.com" in admin.get("/admin/users").text

        pm = browser("pm@example.com")
        am = browser("am@example.com")
        qa = browser("qa@example.com")
        fi = browser("fi@example.com")
        lease = browser("lease@example.com")

        # 2. The PM creates the unit (and becomes its PM).
        resp = pm.post("/units", {"code": "QA-E2E-1", "label": "Sample unit one"})
        assert resp.status_code == 303, resp.text[:300]
        unit_id = resp.headers["location"].rsplit("/", 1)[-1]
        assert pm.get(f"/units/{unit_id}").status_code == 200
        with factory() as s:
            unit = s.get(Unit, unit_id)
            pm_user = s.scalars(select(User).where(User.email == "pm@example.com")).one()
            assert unit is not None and unit.pm_user_id == pm_user.id
            # The inspector and the reviewer are put on the unit (the People box does this).
            for column, email in (("inspector_user_id", "fi"), ("qa_user_id", "qa")):
                person = s.scalars(select(User).where(User.email == f"{email}@example.com")).one()
                setattr(unit, column, person.id)
            s.commit()

        # 3. The field inspector uploads before media, then asks for the assessor (enqueue only).
        resp = fi.upload(
            unit_id,
            "before",
            [
                ("Kitchen", "kitchen.jpg", _photo((200, 180, 160))),
                ("Bath 1", "bath.jpg", _photo((90, 110, 130))),
            ],
        )
        assert resp.status_code == 200, resp.text[:400]
        assert resp.text.count("Stored") >= 2, resp.text[:600]
        resp = fi.post(f"/units/{unit_id}/assess")
        assert resp.status_code == 303, resp.text[:300]
        assert _stage(factory, unit_id) == "draft"  # nothing ran in the request
        with factory() as s:
            jobs = list(s.scalars(select(Job).where(Job.unit_id == unit_id)))
            assert [(j.kind, j.status) for j in jobs] == [("assess_unit", "queued")]
            media = _before_media(s, unit_id)
        models.answer(
            "assessor",
            {
                "issues": [
                    {
                        "ref": "k1",
                        "room": "Kitchen",
                        "category": "paint",
                        "description": "Scuffed and stained kitchen walls",
                        "severity": "moderate",
                        "est_quantity": "400",
                        "quantity_unit": "sq_ft",
                        "confidence": 0.9,
                        "evidence": [{"media_id": media["Kitchen"]}],
                    }
                ]
            },
            {
                "issues": [
                    {
                        "ref": "b1",
                        "room": "Bath 1",
                        "category": "structural",
                        "description": "Soft subfloor next to the tub",
                        "severity": "major",
                        "est_quantity": "1",
                        "quantity_unit": "each",
                        "confidence": 0.8,
                        "evidence": [{"media_id": media["Bath 1"]}],
                    }
                ]
            },
            {"groups": []},
        )
        jobs = _drain(factory, ctx, models)
        assert jobs[-1].status == "done", jobs[-1].error
        assert _stage(factory, unit_id) == "assessed"
        assert "Scuffed" in fi.get(f"/units/{unit_id}/issues").text

        # 4. The PM edits one issue (with the edit token from the page), then asks for the planner.
        with factory() as s:
            issues = {i.room: i for i in s.scalars(select(Issue).where(Issue.unit_id == unit_id))}
            kitchen_id, bath_id = issues["Kitchen"].id, issues["Bath 1"].id
        page = pm.get(f"/units/{unit_id}/issues").text
        seen = re.search(
            rf'action="/units/{unit_id}/issues/{kitchen_id}/edit".*?name="seen" value="([^"]+)"',
            page,
            re.S,
        )
        assert seen, "edit form with a seen token"
        resp = pm.post(
            f"/units/{unit_id}/issues/{kitchen_id}/edit",
            {
                "description": "Scuffed walls <script>alert(1)</script>",
                "severity": "moderate",
                "room": "Kitchen",
                "confirmed_quantity": "380",
                "quantity_unit": "sq_ft",
                "seen": seen.group(1),
            },
        )
        assert resp.status_code == 303, resp.text[:300]
        issue_page = pm.get(f"/units/{unit_id}/issues").text
        assert "<script>alert(1)</script>" not in issue_page
        assert "&lt;script&gt;" in issue_page
        # the same stale token again: refused, nothing overwritten
        resp = pm.post(
            f"/units/{unit_id}/issues/{kitchen_id}/edit",
            {"description": "stale overwrite", "seen": seen.group(1)},
        )
        assert resp.status_code == 409

        resp = pm.post(f"/units/{unit_id}/plan")
        assert resp.status_code == 303
        assert _stage(factory, unit_id) == "assessed"
        models.answer(
            "planner",
            {
                "lines": [
                    {
                        "issue_id": kitchen_id,
                        "description": HOSTILE_LINE,
                        "tier": "medium",
                        "substitution_group": "PAINT-INT-WALL",
                        "procurement_note": None,
                        "task_code": "L-PNT-WALL",
                        "measured_qty": "380",
                        "qty_unit": "sq_ft",
                    },
                    {
                        "issue_id": bath_id,
                        "description": "Replace soft subfloor section",
                        "tier": "high",
                        "substitution_group": None,
                        "procurement_note": "Subfloor repair by a specialist",
                        "task_code": None,
                        "measured_qty": "1",
                        "qty_unit": "each",
                    },
                ]
            },
        )
        jobs = _drain(factory, ctx, models)
        assert jobs[-1].kind == "plan_unit" and jobs[-1].status == "done", jobs[-1].error
        assert _stage(factory, unit_id) == "planned"

        # 5. The PM submits a scope over 15,000 from the plan page's own tokens.
        with factory() as s:
            lines = {
                ln.issue_id: ln
                for ln in s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit_id))
            }
            paint_id, subfloor_id = lines[kitchen_id].id, lines[bath_id].id
            lines[bath_id].labor_rate = Decimal("0")  # no labor task: submit needs a rate
            lines[bath_id].pm_estimate = Decimal(SUBFLOOR_ESTIMATE)  # as saved in its panel
            s.commit()
        page = pm.get(f"/units/{unit_id}/plan").text
        tokens = dict(
            re.findall(
                r'<input type="hidden" name="(stage_seen|lines_seen|choices_seen)" value="([^"]*)"',
                page,
            )
        )
        assert set(tokens) == {"stage_seen", "lines_seen", "choices_seen"}
        form = [
            ("stage_seen", tokens["stage_seen"]),
            ("lines_seen", tokens["lines_seen"]),
            ("choices_seen", tokens["choices_seen"]),
            ("include", paint_id),
            ("include", subfloor_id),
        ]
        total = pm.post(f"/units/{unit_id}/plan/_total", form)
        assert total.status_code == 200
        resp = pm.post(f"/units/{unit_id}/plan/submit", form)
        assert resp.status_code == 303, resp.text[:400]
        assert _stage(factory, unit_id) == "awaiting_am_approval"
        # the same form again, from the now stale tab: 409, nothing changes
        resp = pm.post(f"/units/{unit_id}/plan/submit", form)
        assert resp.status_code == 409
        assert "reload" in resp.text.lower()

        # 6. The asset manager approves it from the inbox.
        inbox = am.get("/approvals").text
        decide = re.search(r'action="/approvals/([^"/]+)/decide"', inbox)
        assert decide, "an approval with a decide form"
        resp = am.post(f"/approvals/{decide.group(1)}/decide", {"decision": "approve"})
        assert resp.status_code == 303, resp.text[:300]
        assert _stage(factory, unit_id) == "approved"
        # a second click on the same approval: 409, not a second effect
        resp = am.post(f"/approvals/{decide.group(1)}/decide", {"decision": "approve"})
        assert resp.status_code == 409

        # 7. The PM sees the draft PO in the inbox, downloads its PDF, signs it.
        inbox = pm.get("/approvals").text
        po_link = re.search(rf'href="/units/{unit_id}/pos/([^"/]+)"', inbox)
        assert po_link, "the PM's inbox lists the draft PO"
        po_id = po_link.group(1)
        draft_pdf = pm.get(f"/units/{unit_id}/pos/{po_id}/pdf")
        assert draft_pdf.status_code == 200
        assert draft_pdf.headers["content-type"] == "application/pdf"
        assert "Draft" in pdf_text(draft_pdf.content)
        resp = pm.post(f"/units/{unit_id}/pos/{po_id}/sign", {"expected_delivery": ""})
        assert resp.status_code == 303, resp.text[:300]
        assert _stage(factory, unit_id) == "in_progress"
        with factory() as s:
            s.get(Unit, unit_id).ready_by = date(
                2027, 6, 30
            )  # work can't be marked complete without it
            s.commit()
        signed_pdf = pdf_text(pm.get(f"/units/{unit_id}/pos/{po_id}/pdf").content)
        assert "Draft" not in signed_pdf
        assert "PAINT" in signed_pdf.upper() or "Kitchen" in signed_pdf
        with factory() as s:
            po = s.get(PurchaseOrder, po_id)
            assert po is not None and po.status == "issued"

        # 8. Tasks done, an invoice split across the two lines, after media.
        with factory() as s:
            task_ids = [t.id for t in s.scalars(select(Task).where(Task.unit_id == unit_id))]
            totals = {
                ln.id: ln.total
                for ln in s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit_id))
            }
        assert task_ids
        for task_id in task_ids:
            resp = pm.post(f"/units/{unit_id}/tasks/{task_id}/status", {"status": "done"})
            assert resp.status_code == 303, resp.text[:300]
        split = {f"split_{lid}": f"{amount:.2f}" for lid, amount in totals.items()}
        invoice_total = sum(totals.values(), Decimal(0))
        resp = pm.post(
            f"/units/{unit_id}/invoices",
            {
                "invoice_ref": "INV-QA-1",
                "kind": "materials",
                "total": f"{invoice_total:.2f}",
                **split,
            },
        )
        assert resp.status_code == 303, resp.text[:300]
        resp = fi.upload(
            unit_id,
            "after",
            [
                ("Kitchen", "kitchen-after.jpg", _photo((240, 240, 235))),
                ("Bath 1", "bath-after.jpg", _photo((210, 205, 200))),
            ],
        )
        assert resp.status_code == 200 and resp.text.count("Stored") >= 2, resp.text[:400]

        # 9. The PM marks it complete (enqueue only); the worker runs QA.
        resp = pm.post(f"/units/{unit_id}/complete")
        assert resp.status_code == 303, resp.text[:300]
        assert _stage(factory, unit_id) == "complete"
        assert pm.post(f"/units/{unit_id}/complete").status_code == 409  # a second click
        models.answer(
            "qa",
            {
                "lines": [
                    {"line_id": paint_id, "verdict": "done_as_specified", "note": ""},
                    {"line_id": subfloor_id, "verdict": "done_as_specified", "note": ""},
                ],
                "photos": [
                    {"issue_id": kitchen_id, "resolved_as_planned": True, "note": ""},
                    {"issue_id": bath_id, "resolved_as_planned": True, "note": ""},
                ],
                "summary": "Both lines look complete.",
            },
        )
        jobs = _drain(factory, ctx, models)
        assert jobs[-1].kind == "qa_unit" and jobs[-1].status == "done", jobs[-1].error
        assert _stage(factory, unit_id) == "qa_review"

        # 10. The PM can read the report but not decide; the QA reviewer decides with report_id.
        assert pm.get(f"/units/{unit_id}/qa").status_code == 200
        page = qa.get(f"/units/{unit_id}/qa").text
        report = re.search(r'name="report_id" value="([^"]+)"', page)
        assert report, "the decide form carries the report id"
        report_id = report.group(1)
        assert (
            pm.post(
                f"/units/{unit_id}/qa/decide", {"report_id": report_id, "decision": "pass"}
            ).status_code
            == 403
        )
        resp = qa.post(
            f"/units/{unit_id}/qa/decide",
            {"report_id": report_id, "decision": "pass", "note": ""},
        )
        assert resp.status_code == 303, resp.text[:300]
        assert _stage(factory, unit_id) == "ready_to_lease"

        # 11. The QA PDF and the bundle.
        report_pdf = qa.get(f"/units/{unit_id}/qa/{report_id}/pdf")
        assert report_pdf.status_code == 200
        assert report_pdf.headers["content-type"] == "application/pdf"
        assert "QA-E2E-1" in pdf_text(report_pdf.content)
        bundle = qa.get(f"/units/{unit_id}/qa/{report_id}/bundle.zip")
        assert bundle.status_code == 200
        assert bundle.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(bundle.content)) as zf:
            assert zf.namelist() == [
                "qa-report.pdf",
                "approved-scope.csv",
                "purchase-orders.csv",
                "media-index.csv",
            ]
            scope_csv = zf.read("approved-scope.csv").decode()
            media_csv = zf.read("media-index.csv").decode()
        assert HOSTILE_LINE not in [c for row in scope_csv.splitlines() for c in row.split(",")]
        assert "'=HYPERLINK" in scope_csv
        assert media_csv.count("\r\n") == 1 + 4  # header + 2 before + 2 after
        with factory() as s:
            assert s.scalars(
                select(QaReport).where(QaReport.unit_id == unit_id)
            ).one().decision == ("passed")

        # 12. Leasing sees the unit, and is sent from the dashboard to the leasing view.
        page = lease.get("/leasing")
        assert page.status_code == 200 and "QA-E2E-1" in page.text
        resp = lease.get("/")
        assert resp.status_code == 303 and resp.headers["location"] == "/leasing"
        # A leasing user can fetch the finished photos of a ready unit, never the before ones.
        with factory() as s:
            before = _before_media(s, unit_id)
            after = _media_of(s, unit_id, "after")
        assert lease.get(f"/units/{unit_id}/media/{after['Kitchen']}").status_code == 200
        assert lease.get(f"/units/{unit_id}/media/{before['Kitchen']}").status_code == 404

        # The stage sequence, no model call outside the worker, headers on every response.
        with factory() as s:
            events = list(
                s.scalars(
                    select(StageEvent).where(StageEvent.unit_id == unit_id).order_by(StageEvent.at)
                )
            )
        assert [(e.from_stage, e.event, e.to_stage) for e in events] == EXPECTED_EVENTS
        assert models.refused == []
        assert all(not f.responses for f in models.fakes.values())
        assert header_failures == []
    finally:
        for b in browsers:
            b.close()


def _media_of(s: Session, unit_id: str, phase: str) -> dict[str, str]:
    from reno_agents.db.models import Media

    return {
        m.room or "": m.id
        for m in s.scalars(select(Media).where(Media.unit_id == unit_id, Media.phase == phase))
    }


def _before_media(s: Session, unit_id: str) -> dict[str, str]:
    return _media_of(s, unit_id, "before")
