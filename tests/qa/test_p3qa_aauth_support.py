"""Shared helpers for the P3QA adversarial auth / session / CSRF / access-control attacks.

No tests live here (pytest collects the module and finds none). The attack modules
``test_p3qa_aauth_*.py`` import these helpers by module name, which works because pytest puts
``tests/qa`` on ``sys.path`` for every test module in it.

Everything runs against a local app built with ``create_app`` on an in-memory SQLite database and
a temporary media store. No real service, credential or model is touched. Planted canary values
(``CANARY-7f3a...``) prove leaks.
"""

import importlib.util
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import (
    Approval,
    Job,
    Media,
    PoLine,
    PurchaseOrder,
    QaReport,
    StageEvent,
    Unit,
    User,
)
from reno_agents.media.store import LocalMediaStore
from reno_agents.services.users import create_user
from reno_agents.web.app import create_app

sys.path.append(str(Path(__file__).resolve().parents[1] / "web"))

from assign_support import assign, assign_free, put  # noqa: E402, F401  (re-exported)

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
PASSWORD = "qa-adversarial-pass-1"  # test-only, 21 characters
ALL_ROLES = ("field_inspector", "pm", "asset_manager", "qa_reviewer", "leasing", "admin")
CANARY = "CANARY-7f3a"
CANARY_B = "CANARY-7f3a-UNIT-B"
COOKIE = "reno_session"
_CSRF_META = re.compile(r'<meta name="csrf-token" content="([^"]+)"')


def _load(name: str) -> ModuleType:
    """A helper module from ``tests/web`` under a unique name (no clash with its conftest)."""
    path = REPO / "tests" / "web" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_p3qa_aauth_{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seed = _load("seed_units")


def settings_for(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "media_root": tmp_path / "media",
        "inventory_csv": SAMPLE / "inventory.csv",
        "labor_csv": SAMPLE / "labor_rates.csv",
        "tier_rules_path": REPO / "config" / "tier_rules.toml",
        "secret_key": "p3qa-aauth-test-signing-key-not-a-secret-0123456789",
    }
    values.update(overrides)
    return Settings(**values)


def memory_engine() -> Engine:
    eng = make_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    return eng


@dataclass
class Env:
    app: FastAPI
    factory: sessionmaker[Session]
    store: LocalMediaStore
    settings: Settings
    engine: Engine

    def client(self) -> TestClient:
        return TestClient(self.app, follow_redirects=False)

    def user(self, *roles: str, email: str | None = None, password: str | None = PASSWORD) -> User:
        address = email or f"aauth-{'-'.join(roles) or 'none'}-{_next()}@example.com"
        with self.factory() as s:
            u = create_user(
                s,
                email=address,
                display_name=address.split("@")[0],
                roles=list(roles),
                password=password,
            )
            s.commit()
            s.refresh(u)
            s.expunge(u)
            return u

    def get(self, model: type[Any], obj_id: str) -> Any:
        with self.factory() as s:
            obj = s.get(model, obj_id)
            if obj is not None:
                s.expunge(obj)
            return obj


_counter = iter(range(1, 10**9))


def _next() -> int:
    return next(_counter)


def make_env(tmp_path: Path, **overrides: Any) -> Iterator[Env]:
    settings = settings_for(tmp_path, **overrides)
    eng = memory_engine()
    factory = make_session_factory(eng)
    store = LocalMediaStore(settings.media_root)
    app = create_app(settings, factory, store)
    try:
        yield Env(app, factory, store, settings, eng)
    finally:
        eng.dispose()


def extract_csrf(html: str) -> str:
    match = _CSRF_META.search(html)
    assert match, "page has no csrf-token meta tag"
    return match.group(1)


def csrf(client: TestClient) -> str:
    resp = client.get("/login")
    assert resp.status_code == 200
    return extract_csrf(resp.text)


def login(client: TestClient, email: str, password: str = PASSWORD, next_url: str = "") -> Any:
    data = {"email": email, "password": password, "csrf_token": csrf(client)}
    if next_url:
        data["next"] = next_url
    return client.post("/login", data=data)


def sign_in(env: Env, client: TestClient, *roles: str) -> User:
    """The new user is also put on the units that exist now (their empty slots)."""
    u = env.user(*roles)
    assert login(client, u.email).status_code == 303
    assign_free(env.factory, u)
    return u


def snapshot(engine: Engine) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every table, as sorted tuples of strings (a cheap "did anything change")."""
    out: dict[str, list[tuple[Any, ...]]] = {}
    with engine.connect() as conn:
        for table in Base.metadata.sorted_tables:
            rows = conn.execute(select(table)).all()
            out[table.name] = sorted(tuple(str(v) for v in row) for row in rows)
    return out


# --- a two-unit world for IDOR attacks ---------------------------------------------------------


@dataclass
class UnitWorld:
    unit_id: str
    photo_id: str
    video_id: str
    frame_id: str
    issue_id: str
    line_id: str
    task_id: str
    po_id: str
    report_id: str
    approval_id: str
    job_id: str
    extra: dict[str, str] = field(default_factory=dict)


def seed_unit(
    env: Env,
    code: str,
    *,
    label: str,
    stage: str = "in_progress",
    pm_user_id: str | None = None,
    canary: str = CANARY,
) -> UnitWorld:
    """A unit holding one of everything a unit-scoped route can name, with canary text."""
    f, store = env.factory, env.store
    unit_id = seed.add_unit(f, code, stage=stage, label=label, pm_user_id=pm_user_id)
    photo_bytes = seed.jpeg_bytes((64, 48), (200, 30, 30)) + canary.encode()
    photo_id = seed.add_media(f, store, unit_id, phase="after", room="Kitchen", data=photo_bytes)
    video_id = seed.add_media(
        f, store, unit_id, phase="before", room="Living", kind="video",
        data=seed.FAKE_MP4 + canary.encode(),
    )  # fmt: skip
    frame_id = seed.add_frame(f, store, video_id, unit_id)
    issue_id = seed.add_issue(f, unit_id, description=f"{canary} issue text")
    line_id = seed.add_line(f, unit_id, description=f"{canary} line text")
    task_id = seed.add_task(f, unit_id, line_id)
    with f() as s:
        po = PurchaseOrder(unit_id=unit_id, supplier=f"{canary} Supply", status="draft",
                           total=Decimal("10.00"))  # fmt: skip
        s.add(po)
        s.flush()
        s.add(PoLine(po_id=po.id, scope_line_id=line_id, sku="SKU-1", qty=1,
                     unit_cost=Decimal("10.00"), amount=Decimal("10.00")))  # fmt: skip
        report = QaReport(
            unit_id=unit_id, result="pass", flags=[], scope_pct=Decimal("100"),
            photo_pct=Decimal("100"), budget_pct=Decimal("0"), timeline_pct=Decimal("0"),
            not_verifiable=0, photos_not_verifiable=0, not_verifiable_line_ids=[],
            budget_spent=Decimal("10"), budget_approved=Decimal("10"),
            planned_finish=date(2026, 11, 18), actual_finish=date(2026, 11, 20),
            line_verdicts=[], photo_results=[], summary=f"{canary} summary", model="test-model",
            decision="pending", created_at=datetime(2026, 11, 22, 9, 0, tzinfo=UTC),
        )  # fmt: skip
        s.add(report)
        approval = Approval(unit_id=unit_id, kind="change_request", total=Decimal("1.00"),
                            decision="pending", note=f"{canary} approval note")  # fmt: skip
        s.add(approval)
        job = Job(kind="assess_unit", unit_id=unit_id, payload={}, status="failed",
                  error=f"{canary} job error")  # fmt: skip
        s.add(job)
        s.commit()
        po_id, report_id, approval_id, job_id = po.id, report.id, approval.id, job.id
    return UnitWorld(
        unit_id=unit_id, photo_id=photo_id, video_id=video_id, frame_id=frame_id,
        issue_id=issue_id, line_id=line_id, task_id=task_id, po_id=po_id, report_id=report_id,
        approval_id=approval_id, job_id=job_id,
    )  # fmt: skip


def mark_completed_by(env: Env, unit_id: str, user_id: str) -> None:
    """Record that ``user_id`` marked the unit's work complete (the QA exclusion rule)."""
    with env.factory() as s:
        s.add(
            StageEvent(unit_id=unit_id, event="work_completed", from_stage="in_progress",
                       to_stage="qa_review", actor_user_id=user_id)
        )  # fmt: skip
        s.commit()


def unit_stage(env: Env, unit_id: str) -> str:
    unit = env.get(Unit, unit_id)
    assert unit is not None
    return str(unit.stage)


def media_count(env: Env, unit_id: str) -> int:
    with env.factory() as s:
        return len(list(s.scalars(select(Media.id).where(Media.unit_id == unit_id))))
