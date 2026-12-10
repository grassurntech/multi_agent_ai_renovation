"""How the plan page groups and sorts its lines, and the choice it remembers."""

from decimal import Decimal

from reno_agents.web.plan_cards import LineView
from reno_agents.web.plan_view import (
    LineGroup,
    ViewChoice,
    budget_bar,
    column_groups,
    cookie_value,
    group_lines,
    parse_view,
)


def _line(
    line_id: str,
    *,
    room: str = "Kitchen",
    tier: str = "high",
    total: str = "100",
    included: bool = True,
    attention: bool = False,
) -> LineView:
    return LineView(
        id=line_id,
        room=room or "Other",
        description=line_id,
        tier=tier,
        quantity="1 each",
        included=included,
        procurement_needed=False,
        procurement_note="",
        estimate="",
        item="",
        materials="0.00",
        labor="0.00",
        total=total,
        supply_install=False,
        si_price="",
        needs_price=False,
        rate_overridden=False,
        room_key=room,
        total_value=Decimal(total),
        needs_attention=attention,
    )


def _ids(group: LineGroup) -> list[str]:
    return [line.id for line in group.lines]


def test_parse_view_query_beats_cookie_and_ignores_unknown() -> None:
    assert parse_view({}, None) == ViewChoice("tiers", "tier", "room")
    assert parse_view({}, "list.room.total") == ViewChoice("list", "room", "total")
    assert parse_view({"sort": "attention"}, "list.room.total") == ViewChoice(
        "list", "room", "attention"
    )
    unknown = {"view": "grid", "group": "<b>", "sort": ""}
    assert parse_view(unknown, "list.room.total") == ViewChoice("list", "room", "total")
    assert parse_view({}, "list.nope.total") == ViewChoice("list", "tier", "total")
    for junk in ("", "list", "list.room.total.extra", "....", "x" * 5000):
        assert parse_view({}, junk) == ViewChoice()
    assert cookie_value(ViewChoice("list", "room", "total")) == "list.room.total"


def test_group_by_room_order_and_subtotals_included_only() -> None:
    lines = [
        _line("a", room="Entry", total="10"),
        _line("b", room="", total="20"),
        _line("c", room="Bath 1", total="30"),
        _line("d", room="Kitchen", total="40"),
        _line("e", room="Kitchen", total="50", included=False),
        _line("f", room="Attic", total="60"),  # not on the room list
    ]

    groups = group_lines(lines, ViewChoice("list", "room", "room"))

    assert [g.label for g in groups] == ["Kitchen", "Bath 1", "Entry", "Attic", "No room"]
    assert [g.key for g in groups] == ["kitchen", "bath-1", "entry", "attic", "no-room"]
    assert (groups[0].count, groups[0].subtotal) == (2, "40.00")


def test_group_by_tier_runs_high_to_low_and_leaves_out_empty_tiers() -> None:
    lines = [_line("a", tier="low"), _line("b", tier="high", total="1234.5")]

    groups = group_lines(lines, ViewChoice("list", "tier", "room"))

    assert [(g.key, g.label, g.subtotal) for g in groups] == [
        ("high", "High", "1,234.50"),
        ("low", "Low", "100.00"),
    ]


def test_sort_attention_first_then_room_stable() -> None:
    lines = [
        _line("4", room="Kitchen"),
        _line("3", room="Entry", attention=True),
        _line("2", room="Kitchen", attention=True),
        _line("1", room="Kitchen"),
    ]

    [group] = group_lines(lines, ViewChoice("list", "tier", "attention"))

    assert _ids(group) == ["2", "3", "1", "4"]


def test_sort_by_total_is_largest_first_and_by_tier_high_first() -> None:
    lines = [
        _line("c", total="5", tier="low"),
        _line("b", total="900", tier="medium"),
        _line("a", total="5", tier="high"),
    ]

    [by_total] = group_lines(lines, ViewChoice("list", "room", "total"))
    [by_tier] = group_lines(lines, ViewChoice("list", "room", "tier"))

    assert _ids(by_total) == ["b", "a", "c"]
    assert _ids(by_tier) == ["a", "b", "c"]


def test_tiers_view_with_room_grouping_subheads_each_column() -> None:
    column = [_line("a", room="Entry"), _line("b", room="Kitchen")]

    by_room = column_groups(column, ViewChoice("tiers", "room", "room"))
    plain = column_groups(column, ViewChoice("tiers", "tier", "room"))

    assert [g.label for g in by_room] == ["Kitchen", "Entry"]
    assert [(g.label, _ids(g)) for g in plain] == [("", ["b", "a"])]
    assert column_groups([], ViewChoice("tiers", "room", "room")) == []


# --- the budget bar ----------------------------------------------------------------------------


def _tiers(high: str = "0", medium: str = "0", low: str = "0") -> dict[str, Decimal]:
    return {"high": Decimal(high), "medium": Decimal(medium), "low": Decimal(low)}


LIMIT = Decimal("15000")


def test_budget_bar_scale_and_marks() -> None:
    bar = budget_bar(_tiers("6000", "3000", "420"), Decimal("12000"), LIMIT, "USD")

    assert (bar.limit_x, bar.budget_x, bar.over) == (1000, 800, False)
    assert [(s.tier, s.x, s.width) for s in bar.segments] == [
        ("high", 0, 400),
        ("medium", 400, 200),
        ("low", 600, 28),
    ]
    assert bar.text == "USD 9,420.00 included · budget USD 12,000.00 · company limit USD 15,000.00"


def test_budget_bar_over_budget() -> None:
    budget = Decimal("12000")
    assert budget_bar(_tiers("12000.01"), budget, LIMIT, "USD").over
    assert not budget_bar(_tiers("12000"), budget, LIMIT, "USD").over
    # past the company limit too: the scale grows to the total, and the marks move left
    big = budget_bar(_tiers("20000"), budget, LIMIT, "USD")
    assert (big.over, big.limit_x, big.budget_x) == (True, 750, 600)
    assert sum(s.width for s in big.segments) == 1000
    # a budget above the company limit doesn't raise what needs approval
    roomy = budget_bar(_tiers("16000"), Decimal("20000"), LIMIT, "USD")
    assert (roomy.over, roomy.budget_x, roomy.limit_x) == (True, 1000, 750)


def test_budget_bar_no_budget_measures_limit() -> None:
    bar = budget_bar(_tiers(medium="7500"), None, LIMIT, "USD")

    assert (bar.budget_x, bar.limit_x, bar.over) == (None, 1000, False)
    assert [(s.tier, s.x, s.width) for s in bar.segments] == [("medium", 0, 500)]
    assert bar.text == "USD 7,500.00 included · company limit USD 15,000.00"
    assert budget_bar(_tiers("15000.01"), None, LIMIT, "USD").over
    # nothing included, and even no limit at all, still draws
    assert budget_bar(_tiers(), None, Decimal("0"), "USD").segments == []
