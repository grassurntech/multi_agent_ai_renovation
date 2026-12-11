"""The unit page's three statuses (delivery and oversight §3), built on the escalation rules."""

from datetime import date, timedelta
from decimal import Decimal

from reno_agents.calc.alerts import Escalation, evaluate_unit
from reno_agents.calc.status import Level, budget_status, timeline_status, unit_status

TODAY = date(2027, 1, 10)
PLANNED = date(2027, 1, 17)


def _escalations(
    *,
    projected: date = PLANNED,
    approved: str = "10000",
    spend: str = "0",
    blocked: dict[str, date] | None = None,
) -> list[Escalation]:
    return evaluate_unit(
        "u1",
        today=TODAY,
        planned_finish=PLANNED,
        projected_finish=projected,
        approved_budget=Decimal(approved),
        projected_spend=Decimal(spend),
        blocked_since=blocked or {},
    )


def _timeline(
    *,
    slip: int | None,
    ready_by: date | None = None,
    move_in_on: date | None = None,
    ready: bool = False,
):
    projected = PLANNED + timedelta(days=slip or 0)
    return timeline_status(
        _escalations(projected=projected),
        slip_days=slip,
        handover=projected,
        ready_by=ready_by,
        move_in_on=move_in_on,
        ready=ready,
    )


# --- timeline -------------------------------------------------------------------------------


def test_slip_of_8_days_is_late_with_default_settings() -> None:
    status = _timeline(slip=8)

    assert status.level is Level.LATE
    assert [r.text for r in status.reasons] == ["8 days behind plan"]
    assert not status.reasons[0].screen_only  # the daily run emails this one


def test_slip_of_3_days_is_at_risk() -> None:
    status = _timeline(slip=3)

    assert status.level is Level.AT_RISK
    assert [r.text for r in status.reasons] == ["3 days behind plan"]


def test_slip_of_exactly_7_days_is_at_risk_not_late() -> None:
    assert _timeline(slip=7).level is Level.AT_RISK


def test_one_day_is_singular() -> None:
    assert [r.text for r in _timeline(slip=1).reasons] == ["1 day behind plan"]


def test_on_plan_is_on_track_with_no_reason() -> None:
    status = _timeline(slip=0)

    assert status.level is Level.ON_TRACK
    assert status.reasons == ()


def test_ahead_of_plan_is_on_track() -> None:
    assert _timeline(slip=-4).level is Level.ON_TRACK


def test_slip_of_0_with_handover_on_ready_by_is_at_risk_and_screen_only() -> None:
    status = _timeline(slip=0, ready_by=PLANNED)

    assert status.level is Level.AT_RISK
    assert [r.screen_only for r in status.reasons] == [True]
    assert status.reasons[0].text == "Handover on the ready-to-lease date"


def test_handover_past_ready_by_is_late_and_screen_only() -> None:
    status = _timeline(slip=0, ready_by=PLANNED - timedelta(days=5))

    assert status.level is Level.LATE
    assert [(r.text, r.screen_only) for r in status.reasons] == [
        ("5 days past the ready-to-lease date", True)
    ]


def test_handover_on_move_in_is_late_handover_after_move_in() -> None:
    status = _timeline(slip=0, move_in_on=PLANNED)

    assert status.level is Level.LATE
    assert [(r.text, r.screen_only) for r in status.reasons] == [("Handover after move-in", True)]


def test_handover_before_move_in_is_on_track() -> None:
    assert _timeline(slip=0, move_in_on=PLANNED + timedelta(days=1)).level is Level.ON_TRACK


def test_the_worst_rule_wins_and_every_reason_is_kept() -> None:
    status = _timeline(slip=3, ready_by=PLANNED, move_in_on=PLANNED + timedelta(days=2))

    assert status.level is Level.LATE
    assert [(r.text, r.screen_only) for r in status.reasons] == [
        ("3 days behind plan", False),
        ("3 days past the ready-to-lease date", True),
        ("Handover after move-in", True),
    ]


def test_ready_unit_ignores_date_checks() -> None:
    status = _timeline(
        slip=0,
        ready_by=PLANNED - timedelta(days=30),
        move_in_on=PLANNED - timedelta(days=30),
        ready=True,
    )

    assert status.level is Level.ON_TRACK
    assert status.reasons == ()


def test_no_slip_figure_is_not_started() -> None:
    status = timeline_status(
        [], slip_days=None, handover=None, ready_by=PLANNED, move_in_on=PLANNED, ready=False
    )

    assert status.level is Level.NOT_STARTED
    assert status.reasons == ()


# --- budget ---------------------------------------------------------------------------------


def _budget(projected: str, approved: str | None = "10000"):
    escalations = [] if approved is None else _escalations(approved=approved, spend=projected)
    return budget_status(
        escalations,
        approved=None if approved is None else Decimal(approved),
        projected=Decimal(projected),
    )


def test_budget_10_point_1_pct_over_is_late_and_10_pct_is_at_risk() -> None:
    assert _budget("11010").level is Level.LATE
    assert _budget("11000").level is Level.AT_RISK


def test_budget_over_reason_says_how_much() -> None:
    assert [r.text for r in _budget("11010").reasons] == ["Projected spend 1,010.00 over approved"]


def test_budget_at_approved_is_on_track() -> None:
    status = _budget("10000")

    assert status.level is Level.ON_TRACK
    assert status.reasons == ()


def test_spend_against_a_zero_budget_is_late() -> None:
    assert _budget("1", approved="0").level is Level.LATE


def test_no_baseline_is_not_started() -> None:
    assert _budget("500", approved=None).level is Level.NOT_STARTED


# --- unit -----------------------------------------------------------------------------------


def _unit(blocked_days: int | None):
    blocked = {} if blocked_days is None else {"t1": TODAY - timedelta(days=blocked_days)}
    return unit_status(_escalations(blocked=blocked), blocked=len(blocked))


def test_blocked_three_days_is_late_one_day_at_risk() -> None:
    # blocked_alert_days is 2 by default: escalated only when blocked for more than that.
    assert _unit(3).level is Level.LATE
    assert _unit(2).level is Level.AT_RISK
    assert _unit(1).level is Level.AT_RISK


def test_blocked_reason_counts_tasks() -> None:
    assert [r.text for r in _unit(1).reasons] == ["1 task blocked"]
    two = unit_status([], blocked=2)
    assert [r.text for r in two.reasons] == ["2 tasks blocked"]


def test_nothing_blocked_is_on_track() -> None:
    assert _unit(None).level is Level.ON_TRACK
    assert _unit(None).reasons == ()


def test_other_escalations_do_not_make_the_unit_late() -> None:
    escalations = _escalations(projected=PLANNED + timedelta(days=30), spend="20000")

    assert unit_status(escalations, blocked=0).level is Level.ON_TRACK
