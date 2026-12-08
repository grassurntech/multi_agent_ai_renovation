"""Adversarial QA: the daily summary is escaped for admins and absent for everyone else."""

from datetime import date

import pytest
from conftest import LoginAs
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import DailySummary

BODY = "<script>alert(1)</script></pre> CANARY-7f3a"


@pytest.mark.parametrize(("role", "sees"), [("admin", True), ("pm", False)])
def test_daily_summary_body(
    role: str,
    sees: bool,
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
) -> None:
    with factory() as s:
        s.add(DailySummary(run_date=date(2026, 12, 1), highlights="h", body=BODY))
        s.commit()
    login_as(role)
    page = client.get("/").text
    assert "<script>alert(1)</script>" not in page
    assert ("CANARY-7f3a" in page) is sees
    assert ("&lt;script&gt;alert(1)" in page) is sees
