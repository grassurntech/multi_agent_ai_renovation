"""P3 functional QA (core): QA batching invariants (Task 6, TD-015), over many random units.

``_plan_batches`` is exercised directly on transient rows (no model, no database): every usable
media item and every row must be sent somewhere, every batch must respect the limits unless it
holds a single item, and a room's rows must travel with that room's media.
"""

import random
from datetime import UTC, datetime, timedelta

import pytest

from reno_agents.config import Settings
from reno_agents.db.models import Issue, Media, ScopeLine, Unit
from reno_agents.media import MB
from reno_agents.services.qa_review import _plan_batches, _Records

ROOMS = ["Kitchen", "Bath 1", "Living", "Bedroom 1", None]
T0 = datetime(2026, 12, 1, tzinfo=UTC)


def _unit_records(rng: random.Random) -> tuple[_Records, dict[str, int]]:
    unit = Unit(id="u", code="U-1", label="U", stage="complete")
    issues, lines = [], []
    for n in range(rng.randint(1, 8)):
        room = rng.choice(ROOMS[:-1])
        issue = Issue(id=f"i{n}", unit_id="u", room=room, description="d", category="paint")
        issues.append(issue)
        lines.append(
            ScopeLine(
                id=f"l{n}",
                unit_id="u",
                issue_id=issue.id,
                room=room if rng.random() < 0.8 else None,
                description="d",
                created_at=T0 + timedelta(seconds=n),
            )
        )
    for n in range(rng.randint(0, 2)):  # change lines with their own room
        lines.append(
            ScopeLine(
                id=f"c{n}",
                unit_id="u",
                issue_id=None,
                room=rng.choice(ROOMS[:-1]),
                description="d",
                created_at=T0 + timedelta(minutes=1, seconds=n),
            )
        )
    before, after, sizes = [], [], {}
    for n in range(rng.randint(0, 25)):
        m = Media(id=f"b{n:02d}", unit_id="u", phase="before", room=rng.choice(ROOMS),
                  created_at=T0 + timedelta(seconds=n))  # fmt: skip
        before.append(m)
        sizes[m.id] = rng.randint(1, 6) * MB
    for n in range(rng.randint(1, 25)):
        m = Media(id=f"a{n:02d}", unit_id="u", phase="after", room=rng.choice(ROOMS),
                  created_at=T0 + timedelta(hours=1, seconds=n))  # fmt: skip
        after.append(m)
        sizes[m.id] = rng.randint(1, 6) * MB
    return _Records(unit=unit, lines=lines, issues=issues, before=before, after=after), sizes


@pytest.mark.parametrize("seed", range(300))
def test_batches_cover_everything_and_fit(seed: int) -> None:
    rng = random.Random(seed)
    rec, sizes = _unit_records(rng)
    settings = Settings(batch_max_items=rng.randint(1, 12), batch_max_mb=rng.randint(1, 20))
    media = [*rec.before, *rec.after]
    batches = _plan_batches(rec, media, sizes, settings)

    assert batches, "at least one batch"
    sent_media = {m.id for b in batches for m in b.media}
    assert sent_media == {m.id for m in media}
    assert {i for b in batches for i in b.line_ids} == {ln.id for ln in rec.lines}
    assert {i for b in batches for i in b.issue_ids} == {i.id for i in rec.issues}
    for b in batches:
        assert b.media, "no batch without media"
        assert len({m.id for m in b.media}) == len(b.media), "no media twice in one batch"
        too_many = len(b.media) > settings.batch_max_items
        too_big = sum(sizes[m.id] for m in b.media) > settings.batch_max_mb * MB
        assert not (too_many or too_big) or len(b.media) == 1, (
            f"batch over limits: {len(b.media)} items, {sum(sizes[m.id] for m in b.media) / MB} MB"
        )


@pytest.mark.parametrize("seed", range(300))
def test_a_rooms_rows_travel_with_that_rooms_after_media(seed: int) -> None:
    rng = random.Random(seed)
    rec, sizes = _unit_records(rng)
    settings = Settings(batch_max_items=rng.randint(2, 12), batch_max_mb=rng.randint(6, 20))
    batches = _plan_batches(rec, [*rec.before, *rec.after], sizes, settings)
    for line in rec.lines:
        room = rec.line_room(line)
        room_after = {m.id for m in rec.after if m.room == room}
        if not room_after:
            continue
        # Some batch that judges this line must hold some of its room's after media.
        judged_with = [b for b in batches if line.id in b.line_ids]
        assert any(room_after & {m.id for m in b.media} for b in judged_with), (
            f"line {line.id} ({room}) is never judged with an after photo of {room}"
        )


def test_single_batch_when_everything_fits() -> None:
    rec, sizes = _unit_records(random.Random(7))
    settings = Settings(batch_max_items=1000, batch_max_mb=10_000)
    [batch] = _plan_batches(rec, [*rec.before, *rec.after], sizes, settings)
    assert batch.line_ids == [ln.id for ln in rec.lines]
    assert batch.issue_ids == [i.id for i in rec.issues]
    assert [m.id for m in batch.media] == [m.id for m in (*rec.before, *rec.after)]
    assert batch.supporting is False
