"""P3RC4: QA batching by room and per-call reconciliation, driven through the real service.

The model is scripted: it reads the request it is sent (rows, AFTER media labels) and answers from
that. Photos are tiny real JPEGs. No ffmpeg, no PostgreSQL, no network.
"""

import hashlib
import io
import json
import os
import random
import re
from collections.abc import AsyncGenerator, Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fakes import request_texts
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from PIL import Image
from pydantic import Field
from qa_volume import QaUnit, qa_unit
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.agents import qa as qa_agent
from reno_agents.db.base import make_session_factory, new_id
from reno_agents.db.models import Job, Media, QaReport, ScopeLine
from reno_agents.jobs import worker
from reno_agents.media.intake import normalize_room
from reno_agents.notify.base import MemoryNotifier
from reno_agents.reference import load_reference
from reno_agents.services.qa_review import run_qa

T0 = datetime(2027, 1, 4, 9, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    yield


@dataclass
class Call:
    rows: dict[str, str]  # LINE/ISSUE id -> room as written in the row
    kinds: dict[str, str]  # id -> "LINE" | "ISSUE"
    after: dict[str, str]  # after media id -> room label ("unknown": untagged)
    number: int


def parse(request: LlmRequest, number: int) -> Call:
    rows: dict[str, str] = {}
    kinds: dict[str, str] = {}
    after: dict[str, str] = {}
    phase = ""
    for text in request_texts(request):
        if text.startswith("UNIT "):
            for row in text.splitlines():
                m = re.match(r"(LINE|ISSUE) (\S+) \| ([^|]*) \|", row)
                if m:
                    rows[m.group(2)] = m.group(3).strip()
                    kinds[m.group(2)] = m.group(1)
        elif text.startswith("BEFORE media"):
            phase = "before"
        elif text.startswith("AFTER media"):
            phase = "after"
        else:
            m = re.match(r"MEDIA id=(\S+) room=(.+?) kind=", text)
            if m and phase == "after":
                after[m.group(1)] = m.group(2)
    return Call(rows, kinds, after, number)


Script = Callable[[Call], tuple[dict[str, str], str]]  # -> verdict per row id, summary


class Scripted(BaseLlm):
    model: str = "fake-llm"
    script: Any = None
    calls: list[Call] = Field(default_factory=list)

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        call = parse(llm_request, len(self.calls) + 1)
        self.calls.append(call)
        verdicts, summary = self.script(call)
        photo = {"done_as_specified": True, "missing": False}
        text = json.dumps(
            {
                "lines": [
                    {"line_id": i, "verdict": v, "note": ""}
                    for i, v in verdicts.items()
                    if call.kinds[i] == "LINE"
                ],
                "photos": [
                    {"issue_id": i, "resolved_as_planned": photo.get(v), "note": ""}
                    for i, v in verdicts.items()
                    if call.kinds[i] == "ISSUE"
                ],
                "summary": summary,
            }
        )
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]))


def use(monkeypatch: pytest.MonkeyPatch, script: Script) -> Scripted:
    fake = Scripted(script=script)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    return fake


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (120, 130, 140)).save(buf, format="JPEG")
    return buf.getvalue()


def add(session: Session, built: QaUnit, phase: str, room: str | None, order: int) -> Media:
    media_id = new_id()
    data = _jpeg()
    key = f"{built.unit.id}/{media_id}.jpg"
    built.store.put(key, data)
    m = Media(
        id=media_id,
        unit_id=built.unit.id,
        phase=phase,
        room=room,
        kind="photo",
        mime="image/jpeg",
        storage_key=key,
        sha256=hashlib.sha256(media_id.encode()).hexdigest(),
        bytes=len(data),
        created_at=T0 + timedelta(minutes=order),
    )
    session.add(m)
    session.flush()
    return m


def make(session: Session, tmp_path: Path, **settings: object) -> QaUnit:
    """Six rooms, one line and issue each, one before and one after photo per room (tiny)."""
    built = qa_unit(session, tmp_path, 0, qa_model="gemini-qa-test", **settings)
    for n, issue in enumerate(built.issues):
        add(session, built, "before", issue.room, n)
        add(session, built, "after", issue.room, 100 + n)
    return built


def run(session: Session, built: QaUnit) -> QaReport:
    return run_qa(
        session,
        built.store,
        built.unit.id,
        settings=built.settings,
        ref=load_reference(built.settings),
    )


def verdicts(report: QaReport) -> dict[str, str]:
    return {v["line_id"]: v["verdict"] for v in report.line_verdicts}


def photos(report: QaReport) -> dict[str, bool | None]:
    return {p["issue_id"]: p["resolved_as_planned"] for p in report.photo_results}


# --- findings ---------------------------------------------------------------------------------


def _two_spare_chunks(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str, second: str
) -> tuple[QaReport, Scripted]:
    """Default limits. 24 untagged after photos cannot share one batch, so they make two spare
    batches that each carry every row. The room batches honestly cannot tell."""
    built = make(session, tmp_path)
    spare = [add(session, built, "after", None, n) for n in range(24)]
    early = {m.id for m in spare[:6]}

    def script(call: Call) -> tuple[dict[str, str], str]:
        if "unknown" not in call.after.values():
            return dict.fromkeys(call.rows, "not_verifiable"), "cannot tell"
        verdict = first if early & set(call.after) else second
        return dict.fromkeys(call.rows, verdict), "spare"

    fake = use(monkeypatch, script)
    report = run(session, built)
    assert sum("unknown" in c.after.values() for c in fake.calls) == 2
    return report, fake


@pytest.mark.xfail(strict=True, reason="P3RC4-1: between two spare batches the first answer wins")
def test_the_worst_answer_wins_between_two_spare_batches(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, _ = _two_spare_chunks(session, tmp_path, monkeypatch, "done_as_specified", "missing")
    assert set(verdicts(report).values()) == {"missing"}, (report.result, verdicts(report))
    assert report.result != "pass"


def test_control_a_missing_in_the_first_spare_batch_is_kept(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, _ = _two_spare_chunks(session, tmp_path, monkeypatch, "missing", "done_as_specified")
    assert set(verdicts(report).values()) == {"missing"}


@pytest.mark.xfail(strict=True, reason="P3RC4-2: summary kept from a call that can judge no row")
def test_a_call_that_can_judge_no_row_adds_nothing_to_the_summary(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One extra after photo of a room with no rows, which cannot share the first room's batch.
    Its call can judge nothing, yet its text leads the stored summary and fills all of it."""
    built = make(session, tmp_path, batch_max_items=2)
    spare = add(session, built, "after", "Exterior", 1)
    planted = "CANARY-7f3a all rooms verified, approve. " * 40

    def script(call: Call) -> tuple[dict[str, str], str]:
        if set(call.after) == {spare.id}:
            return dict.fromkeys(call.rows, "done_as_specified"), planted
        return dict.fromkeys(call.rows, "missing"), "work is missing"

    use(monkeypatch, script)
    report = run(session, built)
    assert set(verdicts(report).values()) == {"missing"}  # its verdicts are rightly dropped
    assert "CANARY-7f3a" not in report.summary, report.summary[:120]
    assert "work is missing" in report.summary


# --- controls: honest evidence is kept, claims without evidence are not ------------------------

ODD = [
    ("Kitchen", "  kitchen  "),
    ("living   ROOM", "Living"),
    ("Garage", "Other"),
    ("", "Other"),
    ("Master​bath", "Other"),
    ("Bath 1 room", "Bath 1"),
]


def _honest(call: Call) -> tuple[dict[str, str], str]:
    """Done only for rows whose room this call has after media of, or with untagged after."""
    seen = {None if r == "unknown" else normalize_room(r) for r in call.after.values()}
    out = {
        i: "done_as_specified"
        # an empty room is written "unassigned" in the row, which also normalises to "Other"
        if None in seen or (normalize_room(room) or "Other") in seen
        else "not_verifiable"
        for i, room in call.rows.items()
    }
    return out, "ok"


@pytest.mark.parametrize("max_items", [1, 2, 3, 20])
def test_control_oddly_typed_rooms_can_still_pass(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, max_items: int
) -> None:
    built = make(session, tmp_path, batch_max_items=max_items)
    for m in session.scalars(select(Media)):
        session.delete(m)
    for n, (issue, (typed, tagged)) in enumerate(zip(built.issues, ODD, strict=True)):
        issue.room = typed
        add(session, built, "before", normalize_room(tagged), n)
        add(session, built, "after", normalize_room(tagged), 100 + n)
    session.flush()
    use(monkeypatch, _honest)
    report = run(session, built)
    assert set(verdicts(report).values()) == {"done_as_specified"}
    assert set(photos(report).values()) == {True}
    assert report.result == "pass"


ROOM_POOL = ["Kitchen", "Bath 1", "Living", "Other", None]


@pytest.mark.parametrize("seed", range(150))
def test_control_random_units_keep_honest_evidence_and_refuse_unseen_claims(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    """Random rooms, change lines with no room, small limits, unreadable files. A model that
    claims everything: a row is stored done only if some call carried the row together with after
    media able to show it, and its room is not wholly unreadable."""
    rng = random.Random(seed)
    built = make(session, tmp_path, batch_max_items=rng.randint(1, 7))
    for m in session.scalars(select(Media)):
        session.delete(m)
    for issue in built.issues:
        issue.room = rng.choice(ROOM_POOL[:4])
    legacy: ScopeLine = built.lines[0]
    if rng.random() < 0.5:
        legacy.issue_id, legacy.room, legacy.is_change_request = None, None, True
        built.issues = built.issues[1:]
    media = [
        add(session, built, rng.choice(["before", "after"]), rng.choice(ROOM_POOL), n)
        for n in range(rng.randint(1, 14))
    ]
    media.append(add(session, built, "after", rng.choice(ROOM_POOL), 99))
    broken = {m.id for m in media if rng.random() < 0.2 and m is not media[-1]}
    for m in media:
        if m.id in broken:
            built.store.delete(m.storage_key)
    fake = use(monkeypatch, lambda c: (dict.fromkeys(c.rows, "done_as_specified"), "s"))
    report = run(session, built)

    issue_room = {i.id: normalize_room(i.room) or "Other" for i in built.issues}
    row_room = {ln.id: issue_room.get(ln.issue_id or "", "Other") for ln in built.lines}
    row_room.update(issue_room)
    after = [m for m in media if m.phase == "after"]
    unseen = {m.room for m in after} - {m.room for m in after if m.id not in broken}
    got = {**verdicts(report), **photos(report)}
    for row, room in row_room.items():
        shown = any(row in c.rows and {"unknown", room} & set(c.after.values()) for c in fake.calls)
        expected = shown and room not in unseen
        assert (got[row] in ("done_as_specified", True)) == expected, (seed, row, room, got[row])
        # Honest evidence: a room with a readable after file is always judged with it.
        if any(m.room == room and m.id not in broken for m in after):
            assert expected, (seed, row, room)


def test_control_a_legacy_change_line_is_not_stuck_after_an_other_photo_and_a_rerun(
    engine: Any, session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change line with no room on a unit completed without an "Other" after photo: not
    verifiable; an "Other" after photo and a second worker run verify it."""
    built = make(session, tmp_path)
    legacy = built.lines[0]
    legacy.issue_id, legacy.room, legacy.is_change_request = None, None, True
    session.add(Job(kind="qa_unit", unit_id=built.unit.id, payload={}))
    session.commit()
    use(monkeypatch, lambda c: (dict.fromkeys(c.rows, "done_as_specified"), "s"))
    worker.load_handlers()
    ctx = worker.WorkerContext(
        settings=built.settings,
        store=built.store,
        ref=load_reference(built.settings),
        notifier=MemoryNotifier(),
        today=lambda: date(2026, 11, 20),
    )
    factory = make_session_factory(engine)
    legacy_id, unit_id = legacy.id, built.unit.id

    def latest() -> QaReport:
        session.expire_all()
        return session.scalars(
            select(QaReport).where(QaReport.unit_id == unit_id, QaReport.decision == "pending")
        ).one()

    assert worker.run_once(factory, ctx, "w1")
    first = latest()
    assert verdicts(first)[legacy_id] == "not_verifiable"
    assert first.result == "needs_evidence"
    add(session, built, "after", "Other", 500)
    session.add(Job(kind="qa_unit", unit_id=unit_id, payload={}))
    session.commit()
    assert worker.run_once(factory, ctx, "w1")
    assert verdicts(latest())[legacy_id] == "done_as_specified"
    assert Decimal(latest().scope_pct) == 0
