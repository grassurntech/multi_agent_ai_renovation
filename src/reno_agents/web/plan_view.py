"""How the plan page arranges its lines: which view, how they're grouped and sorted, and the
choice a browser is remembered to have made. Presentation only: nothing here prices or writes.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from reno_agents.media.intake import ROOMS
from reno_agents.web.plan_cards import TIERS, LineView, money

VIEWS = ("tiers", "list")
GROUPS = ("tier", "room")
SORTS = ("room", "tier", "total", "attention")
COOKIE = "plan_view"
COOKIE_MAX_AGE = 365 * 24 * 60 * 60

_CHOICES = (("view", VIEWS), ("group", GROUPS), ("sort", SORTS))
_TIER_RANK = {key: i for i, (key, _) in enumerate(TIERS)}
_ROOM_RANK = {room: i for i, room in enumerate(ROOMS)}


@dataclass(frozen=True)
class ViewChoice:
    view: str = "tiers"
    group: str = "tier"
    sort: str = "room"


def parse_view(query: Mapping[str, str], cookie: str | None) -> ViewChoice:
    """Each choice from the page address, else from the cookie, else the default. A value that
    isn't one of the choices is ignored."""
    parts = (cookie or "").split(".")
    remembered = dict(zip(("view", "group", "sort"), parts, strict=True)) if len(parts) == 3 else {}
    chosen = {}
    for name, allowed in _CHOICES:
        for value in (query.get(name), remembered.get(name)):
            if value is not None and value in allowed:
                chosen[name] = value
                break
    return ViewChoice(**chosen)


def cookie_value(choice: ViewChoice) -> str:
    return f"{choice.view}.{choice.group}.{choice.sort}"


@dataclass(frozen=True)
class LineGroup:
    key: str  # safe to use in an element id
    label: str
    count: int
    subtotal: str  # included lines only
    lines: list[LineView]


def group_lines(lines: Sequence[LineView], choice: ViewChoice) -> list[LineGroup]:
    """The lines under their headings: by tier (High first) or by room (the room list's order,
    "No room" last), each group sorted as chosen. A group with no line is left out."""
    found: dict[str, list[LineView]] = {}
    for line in lines:
        found.setdefault(line.tier if choice.group == "tier" else line.room_key, []).append(line)
    if choice.group == "tier":
        headings = [(key, key, label) for key, label in TIERS]
    else:
        headings = [
            (name, _slug(name), name or "No room") for name in sorted(found, key=_room_order)
        ]
    return [
        _group(key, label, found[name], choice.sort)
        for name, key, label in headings
        if name in found
    ]


def column_groups(lines: Sequence[LineView], choice: ViewChoice) -> list[LineGroup]:
    """What goes inside one tier column: its lines by room when grouping by room, else all of
    them in one group with no heading."""
    if choice.group == "room":
        return group_lines(lines, choice)
    return [_group("", "", lines, choice.sort)] if lines else []


def group_sums(lines: Sequence[LineView], choice: ViewChoice) -> list[tuple[str, LineGroup]]:
    """(id, group) for every group heading the page shows with this choice. The id is the one
    the heading's count and subtotal carry, so a save can replace them."""
    if choice.view == "list":
        return [(group.key, group) for group in group_lines(lines, choice)]
    if choice.group != "room":
        return []  # the tier columns have their own summaries
    return [
        (f"{tier}-{group.key}", group)
        for tier, _ in TIERS
        for group in column_groups([line for line in lines if line.tier == tier], choice)
    ]


def subtotal(lines: Sequence[LineView]) -> str:
    return money(sum((line.total_value for line in lines if line.included), Decimal("0")))


def _group(key: str, label: str, lines: Sequence[LineView], sort: str) -> LineGroup:
    ordered = sorted(lines, key=lambda line: _sort_key(line, sort))
    return LineGroup(key, label, len(ordered), subtotal(ordered), ordered)


def _sort_key(line: LineView, sort: str) -> tuple[Any, ...]:
    """Ties fall back to the line's id, so the order is the same on every load."""
    room = _room_order(line.room_key)
    by: dict[str, tuple[Any, ...]] = {
        "room": (room,),
        "tier": (_TIER_RANK.get(line.tier, len(_TIER_RANK)),),
        "total": (-line.total_value,),
        "attention": (not line.needs_attention, room),
    }
    return (*by[sort], line.id)


def _room_order(name: str) -> tuple[bool, int, str]:
    """The room list's order; any other name after those, and no room at all last."""
    return (not name, _ROOM_RANK.get(name, len(_ROOM_RANK)), name)


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "no-room"
