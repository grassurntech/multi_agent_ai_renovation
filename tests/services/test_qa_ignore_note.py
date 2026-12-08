"""Functional QA: the written note on what is not being renovated (follow-up 5).

Boundaries, re-runs and merges the first tests did not cover. The model is always a ``FakeLlm``.
"""

# The fixtures are imported from test_assessment.
# ruff: noqa: F401, F811

from collections.abc import Callable

import pytest
from fakes import FakeLlm, request_texts
from sqlalchemy.orm import Session
from test_assessment import (
    NOTE_LINE,
    add_media,
    groups,
    issue,
    marked,
    model_override,
    other_unit,
    out,
    pm,
    settings,
    store,
    stored_issues,
)

from reno_agents.config import Settings
from reno_agents.db.models import Unit, User
from reno_agents.media.store import LocalMediaStore
from reno_agents.services.assessment import (
    NOTE_MATCH,
    IssueEditBlocked,
    run_assessment,
    set_ignore_list,
)


def _set(s: Session, unit: Unit, pm: User, note: str = "", **lists: list[str]) -> None:
    set_ignore_list(
        s,
        unit.id,
        actor_id=pm.id,
        categories=lists.get("categories", []),
        rooms=lists.get("rooms", []),
        note=note,
    )


@pytest.mark.parametrize(
    ("typed", "stored"),
    [
        ("", ""),
        ("   \r\n\t  ", ""),
        ("\x00\x07​", ""),
        ("x" * 500, "x" * 500),
        ("  " + "x" * 500 + "\r\n", "x" * 500),
        ("a b c", "a b c"),
        ("x" * 249 + "\r\n\r\n" + "y" * 250, "x" * 249 + " " + "y" * 250),
        ("\U0001f6aa" * 500, "\U0001f6aa" * 500),
    ],
)
def test_note_is_measured_after_it_is_cleaned(
    session: Session, unit: Unit, pm: User, typed: str, stored: str
) -> None:
    _set(session, unit, pm, typed)
    assert unit.ignore_note == stored


def test_a_refused_note_changes_nothing_else(session: Session, unit: Unit, pm: User) -> None:
    _set(session, unit, pm, "keep me", categories=["paint"], rooms=["Kitchen"])
    with pytest.raises(ValueError, match="500"):
        _set(session, unit, pm, "x" * 501, categories=["flooring"], rooms=[])
    assert (unit.ignore_note, unit.ignore_categories, unit.ignore_rooms) == (
        "keep me",
        ["paint"],
        ["Kitchen"],
    )


def test_note_cannot_change_once_the_unit_is_planned(
    session: Session, unit: Unit, pm: User
) -> None:
    unit.stage = "planned"
    session.flush()
    with pytest.raises(IssueEditBlocked):
        _set(session, unit, pm, "late")
    assert unit.ignore_note == ""


def test_clearing_the_note_brings_left_out_findings_back_on_the_next_run(
    session: Session,
    unit: Unit,
    pm: User,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    m = add_media(session, store, unit.id)
    _set(session, unit, pm, "walls stay")
    model_override(out(marked(m.id)))
    assert run_assessment(session, store, unit.id, settings=settings) == []

    _set(session, unit, pm, "")
    # Second run: the one left-out row is not a person's removal, so nothing is listed for the
    # consolidator and the stale mark is ignored.
    fake = model_override(out(marked(m.id)))
    (back,) = run_assessment(session, store, unit.id, settings=settings)

    assert len(fake.requests) == 1
    assert [i.id for i in stored_issues(session, unit.id)] == [back.id]
    assert not back.removed and back.removed_note is None and not back.kept_despite_ignore


def test_missing_mark_is_false_and_a_category_only_match_has_no_note_text(
    session: Session,
    unit: Unit,
    pm: User,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    m = add_media(session, store, unit.id)
    _set(session, unit, pm, "the cabinets stay", categories=["paint"])
    model_override(
        out(
            issue(m.id, description="by tick only"),
            marked(m.id, ref="r2", category="cabinetry", description="by note only"),
            marked(m.id, ref="r3", description="by both"),
            issue(m.id, ref="r4", category="flooring", description="neither"),
        )
    )

    live = run_assessment(session, store, unit.id, settings=settings)

    assert [i.description for i in live] == ["neither"]
    notes = {i.description: i.removed_note for i in stored_issues(session, unit.id) if i.removed}
    assert notes == {"by tick only": None, "by note only": NOTE_MATCH, "by both": NOTE_MATCH}


@pytest.mark.parametrize(
    ("first", "second", "removed", "tagged"),
    [
        # (marked, severity) of each member of one merged finding
        ((True, "minor"), (True, "major"), True, False),
        ((True, "minor"), (True, "safety"), False, True),
        ((True, "system_level"), (True, "minor"), False, True),
        ((True, "minor"), (False, "safety"), False, False),
        ((False, "minor"), (True, "major"), False, False),
    ],
)
def test_merged_finding_across_batches(
    session: Session,
    unit: Unit,
    pm: User,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
    first: tuple[bool, str],
    second: tuple[bool, str],
    removed: bool,
    tagged: bool,
) -> None:
    a = add_media(session, store, unit.id, order=0)
    b = add_media(session, store, unit.id, order=1)
    _set(session, unit, pm, "walls stay")
    answers = [
        out({**issue(m.id, severity=sev), "matches_note": mark})
        for m, (mark, sev) in ((a, first), (b, second))
    ]
    model_override(*answers, groups(["b1-1", "b2-1"]))

    run_assessment(
        session, store, unit.id, settings=settings.model_copy(update={"batch_max_items": 1})
    )

    (row,) = stored_issues(session, unit.id)
    assert (row.removed, row.kept_despite_ignore) == (removed, tagged)


def test_one_units_note_never_reaches_another_units_run(
    session: Session,
    unit: Unit,
    other_unit: Unit,
    pm: User,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    _set(session, other_unit, pm, "SENTINEL other unit")
    m = add_media(session, store, unit.id)
    fake = model_override(out(marked(m.id)))

    (found,) = run_assessment(session, store, unit.id, settings=settings)

    sent = "\n".join(request_texts(fake.requests[0]))
    assert "SENTINEL" not in sent and NOTE_LINE not in sent
    assert not found.removed


def test_a_note_written_around_the_service_is_still_cleaned_and_clipped(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    m = add_media(session, store, unit.id)
    unit.ignore_note = "a\nb|c " + "z" * 2000
    session.flush()
    fake = model_override(out(issue(m.id)))

    run_assessment(session, store, unit.id, settings=settings)

    intro = request_texts(fake.requests[0])[0].splitlines()
    (line,) = [ln for ln in intro if ln.startswith(NOTE_LINE)]
    assert line.startswith(f"{NOTE_LINE} a b/c z") and len(line) == len(NOTE_LINE) + 1 + 500
    assert len(intro) == 3  # unit facts, note, batch request
