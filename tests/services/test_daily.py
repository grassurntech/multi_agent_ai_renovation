"""Daily run: projections, escalations and the portfolio summary (plan Task 11).

Every number in the summary is computed and rendered by code. The model only writes the
highlights paragraph, and only unit codes that exist survive its ``watch_units`` (Review Focus 5:
the run happens once a day, and each escalation is sent once until it gets worse).
"""

import json
import os
from collections.abc import Callable, Iterator, Sequence
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
from fakes import FakeLlm, assert_has_preamble, request_texts
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.agents import coordinator as coordinator_agent
from reno_agents.agents.coordinator import SummaryOutput, build_summary_agent
from reno_agents.calc.schedule import ScheduleTask, WorkCalendar, project_finish
from reno_agents.config import Settings
from reno_agents.db.base import utcnow
from reno_agents.db.models import (
    Approval,
    Baseline,
    CostEntry,
    DailySummary,
    EscalationSent,
    Job,
    PurchaseOrder,
    QaReport,
    ScopeLine,
    Task,
    Unit,
    User,
)
from reno_agents.jobs import worker
from reno_agents.jobs.locks import try_acquire
from reno_agents.notify.base import MemoryNotifier, SentMessage
from reno_agents.reference import Reference, load_reference
from reno_agents.services import daily
from reno_agents.services.daily import FALLBACK_HIGHLIGHTS, daily_run, unit_projection

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
TODAY = date(2026, 12, 1)  # a Tuesday
D = Decimal


# --- fixtures -------------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def settings() -> Settings:
    return Settings(
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
    )


@pytest.fixture
def model_override(monkeypatch: pytest.MonkeyPatch) -> Callable[[list[str]], FakeLlm]:
    """Make the summary agent use a ``FakeLlm`` with these canned responses. Returns the fake."""

    def use(responses: list[str]) -> FakeLlm:
        fake = FakeLlm(responses)
        monkeypatch.setattr(coordinator_agent, "build_model", lambda name: fake)
        return fake

    return use


@pytest.fixture
def quiet_model(model_override: Callable[[list[str]], FakeLlm]) -> FakeLlm:
    return model_override([_summary("All quiet.")] * 10)


@pytest.fixture
def pm(session: Session) -> User:
    return _user(session, "pm@example.com", ["pm"])


@pytest.fixture
def am(session: Session) -> User:
    return _user(session, "am@example.com", ["asset_manager"])


def _user(s: Session, email: str, roles: list[str], *, active: bool = True) -> User:
    u = User(email=email, display_name=email.split("@")[0], roles=roles, active=active)
    s.add(u)
    s.flush()
    return u


def _summary(highlights: str, watch: Sequence[str] = ()) -> str:
    return json.dumps({"highlights": highlights, "watch_units": list(watch)})


def _unit(
    s: Session,
    code: str,
    pm: User | None,
    *,
    budget: Decimal = Decimal("1000.00"),
    planned_finish: date = date(2026, 12, 31),
    approved_on: date = date(2026, 11, 2),
    stage: str = "in_progress",
) -> Unit:
    u = Unit(
        code=code,
        label=code,
        stage=stage,
        pm_user_id=pm.id if pm else None,
        approved_on=approved_on,
    )
    s.add(u)
    s.flush()
    s.add(
        Baseline(
            unit_id=u.id,
            version=1,
            start_on=approved_on,
            planned_finish=planned_finish,
            approved_budget=budget,
        )
    )
    s.flush()
    return u


def _line(
    s: Session,
    unit: Unit,
    total: Decimal,
    *,
    status: str = "approved",
    actual: Sequence[Decimal] = (),
    included: bool = True,
) -> ScopeLine:
    line = ScopeLine(
        unit_id=unit.id,
        tier="medium",
        description="Repaint walls",
        measured_qty=D("1"),
        qty_unit="each",
        materials=total,
        labor=D("0"),
        total=total,
        procurement_needed=False,
        included=included,
        status=status,
    )
    s.add(line)
    s.flush()
    for amount in actual:
        s.add(CostEntry(scope_line_id=line.id, kind="materials", amount=amount))
    s.flush()
    return line


def _task(
    s: Session,
    unit: Unit,
    line: ScopeLine,
    *,
    remaining: Decimal = Decimal("8"),
    status: str = "not_started",
    trade: str = "paint",
    materials_ready: date | None = None,
    blocked_since: date | None = None,
    done_on: date | None = None,
) -> Task:
    task = Task(
        unit_id=unit.id,
        scope_line_id=line.id,
        trade=trade,
        hours=remaining,
        remaining_hours=remaining,
        status=status,
        planned_start=date(2026, 11, 2),
        planned_finish=date(2026, 11, 3),
        materials_ready=materials_ready,
        blocked_since=blocked_since,
        done_on=done_on,
    )
    s.add(task)
    s.flush()
    return task


def _run(
    s: Session,
    settings: Settings,
    notifier: MemoryNotifier,
    *,
    today: date = TODAY,
    holder: str = "job-1",
) -> DailySummary | None:
    return daily_run(s, today=today, notifier=notifier, settings=settings, holder=holder)


def _summaries(notifier: MemoryNotifier) -> list[SentMessage]:
    return [m for m in notifier.sent if m.subject.startswith("[Reno] Daily summary")]


def _escalations(notifier: MemoryNotifier) -> list[SentMessage]:
    return [m for m in notifier.sent if not m.subject.startswith("[Reno] Daily summary")]


# --- the summary agent ----------------------------------------------------------------------------


def test_summary_agent_has_preamble_and_no_placeholders() -> None:
    agent = build_summary_agent("gemini-flash-latest")
    assert_has_preamble(agent)
    assert isinstance(agent.instruction, str)
    assert "{" not in agent.instruction and "}" not in agent.instruction
    assert agent.output_schema is SummaryOutput and agent.output_key == "summary"


def test_summary_output_limits() -> None:
    with pytest.raises(ValueError):
        SummaryOutput(highlights="x" * 1201, watch_units=[])
    with pytest.raises(ValueError):
        SummaryOutput(highlights="ok", watch_units=[f"U-{i}" for i in range(11)])


# --- projections ----------------------------------------------------------------------------------


def test_projected_spend_rule(session: Session, settings: Settings, pm: User) -> None:
    u = _unit(session, "U-1", pm)
    _line(session, u, D("500.00"), status="done", actual=[D("300.00")])  # done: actual
    _line(session, u, D("400.00"), actual=[D("100.00")])  # open, under: approved total
    _line(session, u, D("200.00"), actual=[D("150.00"), D("100.00")])  # open, over: actual
    _line(session, u, D("999.00"), status="proposed")  # not approved: ignored
    _line(session, u, D("888.00"), included=False)  # excluded: ignored

    _, spend = unit_projection(session, u, today=TODAY, settings=settings)

    assert spend == D("950.00")


def test_projected_finish_reschedules_open_tasks(
    session: Session, settings: Settings, pm: User
) -> None:
    u = _unit(session, "U-1", pm)
    line = _line(session, u, D("100.00"))
    _task(session, u, line, status="done", remaining=D("0"), done_on=date(2026, 11, 20))
    _task(session, u, line, remaining=D("16"), materials_ready=date(2026, 12, 7))
    _task(session, u, line, remaining=D("4"), trade="repairs")

    finish, _ = unit_projection(session, u, today=TODAY, settings=settings)

    expected = project_finish(
        [
            ScheduleTask("a", "paint", D("16"), date(2026, 12, 7)),
            ScheduleTask("b", "repairs", D("4"), None),
        ],
        TODAY,
        date(2026, 11, 2),
        date(2026, 11, 20),
        WorkCalendar(settings.workdays, settings.holidays),
        settings.hours_per_day,
    )
    assert finish == expected and finish > date(2026, 12, 7)


def test_projected_finish_with_all_tasks_done_is_last_done_day(
    session: Session, settings: Settings, pm: User
) -> None:
    u = _unit(session, "U-1", pm)
    line = _line(session, u, D("100.00"), status="done")
    _task(session, u, line, status="done", remaining=D("0"), done_on=date(2026, 11, 25))
    _task(session, u, line, status="done", remaining=D("0"), done_on=date(2026, 11, 20))

    finish, _ = unit_projection(session, u, today=TODAY, settings=settings)

    assert finish == date(2026, 11, 25)


# --- escalations ----------------------------------------------------------------------------------


def _slipping_unit(s: Session, pm: User) -> tuple[Unit, Task]:
    """Planned to finish 2026-11-20; work waits for materials on 2026-12-07, so it slips."""
    u = _unit(s, "U-SLIP", pm, planned_finish=date(2026, 11, 20))
    line = _line(s, u, D("1000.00"))
    task = _task(s, u, line, remaining=D("8"), materials_ready=date(2026, 12, 7))
    return u, task


def test_escalation_sent_immediately_to_pm_and_deduped_next_day(
    session: Session, settings: Settings, pm: User, am: User, quiet_model: FakeLlm
) -> None:
    u, task = _slipping_unit(session, pm)
    notifier = MemoryNotifier()

    assert _run(session, settings, notifier) is not None
    [first] = _escalations(notifier)
    assert first.to == ("pm@example.com",)
    assert first.subject == "[Reno] U-SLIP: slip"
    assert "2026-11-20" in first.body
    sent = session.scalars(select(EscalationSent)).one()
    assert (sent.unit_id, sent.kind, sent.key) == (u.id, "slip", "unit")
    first_magnitude = sent.magnitude

    # Next day, same projected finish: same slip, not re-sent.
    notifier.sent.clear()
    assert _run(session, settings, notifier, today=TODAY + timedelta(days=1)) is not None
    assert _escalations(notifier) == []

    # The day after, more work remains: a worse slip is re-sent.
    task.remaining_hours = D("40")
    session.flush()
    notifier.sent.clear()
    assert _run(session, settings, notifier, today=TODAY + timedelta(days=2)) is not None
    [worse] = _escalations(notifier)
    assert worse.subject == "[Reno] U-SLIP: slip"
    assert session.scalars(select(EscalationSent)).one().magnitude > first_magnitude


def test_overspend_and_blocked_escalations(
    session: Session, settings: Settings, pm: User, quiet_model: FakeLlm
) -> None:
    u = _unit(session, "U-2", pm, budget=D("1000.00"))
    line = _line(session, u, D("1000.00"), actual=[D("1200.00")])
    _task(session, u, line, status="blocked", blocked_since=TODAY - timedelta(days=3))
    notifier = MemoryNotifier()

    _run(session, settings, notifier)

    subjects = sorted(m.subject for m in _escalations(notifier))
    assert subjects == ["[Reno] U-2: blocked", "[Reno] U-2: overspend"]
    assert all(m.to == ("pm@example.com",) for m in _escalations(notifier))


def test_zero_budget_spend_escalates(
    session: Session, settings: Settings, pm: User, quiet_model: FakeLlm
) -> None:
    u = _unit(session, "U-0", pm, budget=D("0.00"))
    _line(session, u, D("0.00"), actual=[D("50.00")])
    notifier = MemoryNotifier()

    _run(session, settings, notifier)

    [m] = _escalations(notifier)
    assert m.subject == "[Reno] U-0: overspend"


def test_rebaseline_resets_slip_dedup(
    session: Session, settings: Settings, pm: User, quiet_model: FakeLlm
) -> None:
    u, _ = _slipping_unit(session, pm)
    notifier = MemoryNotifier()
    _run(session, settings, notifier)
    assert len(_escalations(notifier)) == 1

    # An approved change request writes baseline v2 (still slipping, by less): sent again.
    session.add(
        Baseline(
            unit_id=u.id,
            version=2,
            start_on=date(2026, 11, 2),
            planned_finish=date(2026, 11, 27),
            approved_budget=D("1000.00"),
            created_at=utcnow() + timedelta(seconds=1),
        )
    )
    session.flush()
    notifier.sent.clear()
    _run(session, settings, notifier, today=TODAY + timedelta(days=1))

    [again] = _escalations(notifier)
    assert "2026-11-27" in again.body


def test_unit_without_pm_is_not_escalated_or_recorded(
    session: Session, settings: Settings, am: User, quiet_model: FakeLlm
) -> None:
    _unit(session, "U-NOPM", None, planned_finish=date(2026, 11, 1))
    notifier = MemoryNotifier()

    summary = _run(session, settings, notifier)

    assert _escalations(notifier) == []
    assert session.scalars(select(EscalationSent)).all() == []
    assert summary is not None and "U-NOPM" in summary.body  # still at risk in the summary


# --- once a day -----------------------------------------------------------------------------------


def test_daily_run_twice_same_day_sends_once(
    session: Session, settings: Settings, pm: User, am: User, quiet_model: FakeLlm
) -> None:
    _slipping_unit(session, pm)
    notifier = MemoryNotifier()

    assert _run(session, settings, notifier, holder="job-1") is not None
    assert _run(session, settings, notifier, holder="job-1") is None  # same holder: row exists
    assert _run(session, settings, notifier, holder="job-2") is None  # other holder: lock

    assert len(_summaries(notifier)) == 1
    assert len(_escalations(notifier)) == 1
    assert len(session.scalars(select(DailySummary)).all()) == 1


def test_concurrent_holder_blocked_by_lock(
    session: Session, settings: Settings, pm: User, am: User, quiet_model: FakeLlm
) -> None:
    _slipping_unit(session, pm)
    assert try_acquire(session, f"daily:{TODAY.isoformat()}", "other-worker", 3600)
    notifier = MemoryNotifier()

    assert _run(session, settings, notifier, holder="job-1") is None

    assert notifier.sent == []
    assert session.scalars(select(DailySummary)).all() == []
    assert session.scalars(select(EscalationSent)).all() == []
    assert quiet_model.requests == []


# --- the summary ----------------------------------------------------------------------------------


def test_summary_numbers_come_from_code_not_model(
    session: Session,
    settings: Settings,
    pm: User,
    am: User,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    u = _unit(session, "U-1", pm, budget=D("1000.00"))
    _line(session, u, D("600.00"), actual=[D("250.00")])
    _line(session, u, D("400.00"), status="done", actual=[D("150.00")])
    fake = model_override([_summary("We spent $999,999 this week.", ["U-1", "NOPE-9", "U-1"])])
    notifier = MemoryNotifier()

    summary = _run(session, settings, notifier)

    assert summary is not None
    assert summary.highlights == "We spent $999,999 this week."
    body = summary.body
    assert "Approved: 1000.00" in body
    assert "Spent: 400.00" in body
    assert "Projected: 750.00" in body
    assert "Watch: U-1\n" in body and "NOPE-9" not in body
    [sent] = _summaries(notifier)
    assert sent.body == body
    assert sorted(sent.to) == ["am@example.com", "pm@example.com"]
    # The model saw the facts as JSON in the message, with no database ids.
    texts = "\n".join(request_texts(fake.requests[0]))
    assert '"approved": "1000.00"' in texts and u.id not in texts


def test_model_failure_still_sends_figures(
    session: Session,
    settings: Settings,
    pm: User,
    am: User,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    u = _unit(session, "U-1", pm)
    _line(session, u, D("1000.00"), actual=[D("100.00")])
    model_override(["not json", "still not json"])
    notifier = MemoryNotifier()

    summary = _run(session, settings, notifier)

    assert summary is not None and summary.highlights == FALLBACK_HIGHLIGHTS
    [sent] = _summaries(notifier)
    assert FALLBACK_HIGHLIGHTS in sent.body and "Spent: 100.00" in sent.body


def test_summary_recipients_are_active_pms_and_asset_managers(
    session: Session, settings: Settings, pm: User, am: User, quiet_model: FakeLlm
) -> None:
    _user(session, "old@example.com", ["pm"], active=False)
    _user(session, "viewer@example.com", ["viewer"])
    _user(session, "both@example.com", ["pm", "asset_manager"])
    notifier = MemoryNotifier()

    _run(session, settings, notifier)

    [sent] = _summaries(notifier)
    assert sent.subject == "[Reno] Daily summary 2026-12-01"
    assert sent.to == ("am@example.com", "both@example.com", "pm@example.com")


def test_summary_lists_stages_completions_and_pending_decisions(
    session: Session, settings: Settings, pm: User, am: User, quiet_model: FakeLlm
) -> None:
    _unit(session, "U-1", pm)
    done = _unit(session, "U-DONE", pm, stage="qa_review")
    done.completed_on = TODAY - timedelta(days=1)
    planned = Unit(code="U-PLAN", label="planned", stage="planned")
    session.add(planned)
    session.flush()
    session.add(Approval(unit_id=planned.id, kind="scope", total=D("10.00")))
    session.add(PurchaseOrder(unit_id=done.id, supplier="Supplier A", total=D("5.00")))
    session.add(
        QaReport(
            unit_id=done.id,
            result="pass",
            scope_pct=D("0"),
            photo_pct=D("0"),
            budget_pct=D("0"),
            timeline_pct=D("0"),
            not_verifiable=0,
            photos_not_verifiable=0,
            budget_spent=D("0"),
            budget_approved=D("0"),
            planned_finish=TODAY,
            line_verdicts={},
            photo_results={},
            summary="",
            model="fake",
        )
    )
    session.flush()
    notifier = MemoryNotifier()

    summary = _run(session, settings, notifier)

    assert summary is not None
    body = summary.body
    for text in (
        "in_progress: 1",
        "qa_review: 1",
        "planned: 1",
        "Completed yesterday\n  U-DONE",
        "Approvals pending: 1",
        "Draft POs: 1",
        "QA reviews pending: 1",
    ):
        assert text in body, text


def test_unit_whose_projection_fails_is_listed_not_fatal(
    session: Session, settings: Settings, pm: User, am: User, quiet_model: FakeLlm
) -> None:
    u = _unit(session, "U-BAD", pm)
    line = _line(session, u, D("100.00"))
    _task(session, u, line, trade="not-a-trade")
    notifier = MemoryNotifier()

    summary = _run(session, settings, notifier)

    assert summary is not None
    assert "U-BAD: finish unavailable" in summary.body


def test_unit_code_text_is_kept_on_one_line(
    session: Session, settings: Settings, pm: User, am: User, quiet_model: FakeLlm
) -> None:
    u = _unit(session, "U-9\nBcc: x@example.com", pm, planned_finish=date(2026, 11, 1))
    _task(session, u, _line(session, u, D("10.00")), materials_ready=TODAY)
    notifier = MemoryNotifier()

    _run(session, settings, notifier)

    [esc] = _escalations(notifier)
    assert "\n" not in esc.subject and "\r" not in esc.subject


# --- the job handler ------------------------------------------------------------------------------


@pytest.fixture
def file_factory(tmp_path: Path) -> Iterator[Any]:
    from reno_agents.db.base import Base, make_engine, make_session_factory

    eng = make_engine(f"sqlite:///{tmp_path / 'daily.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng)
    eng.dispose()


@pytest.fixture
def ref(settings: Settings) -> Reference:
    return load_reference(settings)


def _ctx(settings: Settings, ref: Reference, notifier: Any) -> worker.WorkerContext:
    return worker.WorkerContext(
        settings=settings,
        store=cast(Any, object()),
        ref=ref,
        notifier=notifier,
        today=lambda: TODAY,
    )


def _seed(factory: Any) -> str:
    from reno_agents.jobs.queue import enqueue

    with factory() as s:
        _user(s, "am@example.com", ["asset_manager"])
        job = enqueue(s, "daily_run")
        job.run_after = utcnow()
        s.commit()
        return job.id


def test_daily_run_handler_is_registered() -> None:
    worker.load_handlers()
    assert worker.HANDLERS["daily_run"] is daily.daily_run_job


def test_worker_runs_daily_job(
    file_factory: Any, settings: Settings, ref: Reference, quiet_model: FakeLlm
) -> None:
    _seed(file_factory)
    notifier = MemoryNotifier()

    assert worker.run_once(file_factory, _ctx(settings, ref, notifier), "w1") is True

    with file_factory() as s:
        assert s.scalars(select(Job)).one().status == "done"
        assert s.scalars(select(DailySummary)).one().run_date == TODAY
    assert len(_summaries(notifier)) == 1


class _FailOnce(MemoryNotifier):
    def __init__(self) -> None:
        super().__init__()
        self.failed = False

    def send(self, to: Sequence[str], subject: str, body: str) -> None:
        if not self.failed:
            self.failed = True
            raise ConnectionError("mail relay down")
        super().send(to, subject, body)


def test_retry_of_the_same_job_reacquires_its_lock(
    file_factory: Any, settings: Settings, ref: Reference, quiet_model: FakeLlm
) -> None:
    job_id = _seed(file_factory)
    notifier = _FailOnce()
    ctx = _ctx(settings, ref, notifier)

    assert worker.run_once(file_factory, ctx, "w1") is True
    with file_factory() as s:
        job = s.get(Job, job_id)
        assert job is not None and job.status == "queued"
        assert s.scalars(select(DailySummary)).all() == []  # rolled back

    # Past the retry backoff. The lock (held by the job id, 1 h TTL) is still live, and the
    # retry is the same holder, so it gets the lock back.
    assert worker.run_once(file_factory, ctx, "w2", now=lambda: utcnow() + timedelta(minutes=10))
    with file_factory() as s:
        assert s.get(Job, job_id).status == "done"  # type: ignore[union-attr]
        assert s.scalars(select(DailySummary)).one().run_date == TODAY
    assert len(_summaries(notifier)) == 1


# --- review findings -----------------------------------------------------------------------------


class _FailFor(MemoryNotifier):
    """Raises for a message to ``bad`` alone, or whose subject starts with ``bad_subject``."""

    def __init__(self, bad: str = "", bad_subject: str = "") -> None:
        super().__init__()
        self.bad, self.bad_subject = bad, bad_subject

    def send(self, to: Sequence[str], subject: str, body: str) -> None:
        if (self.bad and tuple(to) == (self.bad,)) or (
            self.bad_subject and subject.startswith(self.bad_subject)
        ):
            raise ConnectionError("rejected")
        super().send(to, subject, body)


def test_failed_escalation_send_is_not_recorded_and_others_still_go(
    session: Session, settings: Settings, pm: User, am: User, quiet_model: FakeLlm
) -> None:
    other = _user(session, "pm2@example.com", ["pm"])
    _slipping_unit(session, pm)
    u2 = _unit(session, "U-OTHER", other, planned_finish=date(2026, 11, 20))
    _task(session, u2, _line(session, u2, D("10.00")), materials_ready=date(2026, 12, 7))
    notifier = _FailFor(bad="pm2@example.com")

    assert _run(session, settings, notifier) is not None

    assert [m.subject for m in _escalations(notifier)] == ["[Reno] U-SLIP: slip"]
    assert len(_summaries(notifier)) == 1
    [row] = session.scalars(select(EscalationSent)).all()
    assert row.unit_id != u2.id

    # Next day the failed one is tried again; the delivered one is not repeated.
    notifier = _FailFor()
    _run(session, settings, notifier, today=TODAY + timedelta(days=1))
    assert [m.subject for m in _escalations(notifier)] == ["[Reno] U-OTHER: slip"]


def test_summary_send_failure_sends_no_escalation_and_raises(
    session: Session, settings: Settings, pm: User, am: User, quiet_model: FakeLlm
) -> None:
    _slipping_unit(session, pm)
    notifier = _FailFor(bad_subject="[Reno] Daily summary")

    with pytest.raises(ConnectionError):
        _run(session, settings, notifier)

    assert notifier.sent == []  # the worker rolls back and retries with nothing sent


def test_lost_claim_before_sending_sends_nothing(
    file_factory: Any, settings: Settings, ref: Reference, quiet_model: FakeLlm
) -> None:
    from sqlalchemy import update

    from reno_agents.jobs.queue import ClaimLost, claim_next

    _seed(file_factory)
    notifier = MemoryNotifier()
    with file_factory() as s:
        job = claim_next(s, "w1", utcnow())
        assert job is not None
        # Meanwhile the job went stale and another worker re-claimed it.
        with file_factory() as other:
            other.execute(update(Job).values(attempts=2, locked_by="w2"))
            other.commit()
        with pytest.raises(ClaimLost):
            daily.daily_run_job(s, job, _ctx(settings, ref, notifier))
    assert notifier.sent == []


def test_projection_failure_still_raises_overspend_and_blocked(
    session: Session, settings: Settings, pm: User, am: User, quiet_model: FakeLlm
) -> None:
    u = _unit(session, "U-BAD", pm, budget=D("100.00"))
    line = _line(session, u, D("100.00"), actual=[D("500.00")])
    _task(session, u, line, trade="not-a-trade")
    _task(session, u, line, status="blocked", blocked_since=TODAY - timedelta(days=30))
    notifier = MemoryNotifier()

    summary = _run(session, settings, notifier)

    assert sorted(m.subject for m in _escalations(notifier)) == [
        "[Reno] U-BAD: blocked",
        "[Reno] U-BAD: overspend",
    ]
    assert summary is not None and "U-BAD: finish unavailable, overspend, blocked" in summary.body


def test_capped_overspend_is_not_resent_daily(
    session: Session, settings: Settings, pm: User, quiet_model: FakeLlm
) -> None:
    u = _unit(session, "U-HUGE", pm, budget=D("0.01"))
    _line(session, u, D("0.01"), actual=[D("999999999.99")])
    notifier = MemoryNotifier()

    _run(session, settings, notifier)
    _run(session, settings, notifier, today=TODAY + timedelta(days=1))

    assert len(_escalations(notifier)) == 1


def test_blocked_message_names_the_work_not_the_task_id(
    session: Session, settings: Settings, pm: User, quiet_model: FakeLlm
) -> None:
    u = _unit(session, "U-B", pm)
    task = _task(
        session,
        u,
        _line(session, u, D("10.00")),
        status="blocked",
        blocked_since=TODAY - timedelta(days=3),
    )
    notifier = MemoryNotifier()

    _run(session, settings, notifier)

    [m] = _escalations(notifier)
    assert task.id not in m.body and u.id not in m.body
    assert "paint" in m.body and "Repaint walls" in m.body and "3 days" in m.body
