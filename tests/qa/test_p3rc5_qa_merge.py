"""P3RC5: merging several QA batches' answers into the stored verdicts, photo results, notes and
summary. Scripted model, tiny JPEGs, no network."""

import itertools
import json
import os
import random
from collections.abc import AsyncGenerator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import Field
from sqlalchemy.orm import Session
from test_p3rc4_qa_rooms import Call, add, make, parse, photos, run, verdicts

from reno_agents.agents import qa as qa_agent
from reno_agents.domain.enums import LineVerdict
from reno_agents.services import qa_review


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    yield


# Answer of one call: (verdict per row id, photo result per row id, note, summary)
Answer = tuple[dict[str, str], dict[str, bool | None], str, str]


class Scripted(BaseLlm):
    model: str = "fake-llm"
    script: Any = None
    calls: list[Call] = Field(default_factory=list)

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        call = parse(llm_request, len(self.calls) + 1)
        self.calls.append(call)
        said, shots, note, summary = self.script(call)
        text = json.dumps(
            {
                "lines": [
                    {"line_id": i, "verdict": v, "note": note}
                    for i, v in said.items()
                    if call.kinds[i] == "LINE"
                ],
                "photos": [
                    {"issue_id": i, "resolved_as_planned": v, "note": note}
                    for i, v in shots.items()
                    if call.kinds[i] == "ISSUE"
                ],
                "summary": summary,
            }
        )
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]))


def use(monkeypatch: pytest.MonkeyPatch, script: Callable[[Call], Answer]) -> Scripted:
    fake = Scripted(script=script)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    return fake


def _check_merge(seed: int) -> None:
    """Many ids sharing one ``weak`` set, batches that answer only some of them, spare and room
    batches in any order. Worst verifiable room answer, else worst verifiable spare answer, else
    "not verifiable"; the note belongs to an answer equal to the kept one, from the right kind."""
    rng = random.Random(seed)
    values, rank = rng.choice(
        [
            (list(LineVerdict), qa_review._VERDICT_RANK.__getitem__),
            ([None, True, False], qa_review._photo_rank),
        ]
    )
    ids = ["a", "b", "c"]
    batches = [
        (rng.random() < 0.5, {i: rng.choice(values) for i in ids if rng.random() < 0.7})
        for _ in range(rng.randint(1, 8))
    ]
    kept: dict[str, Any] = {}
    notes: dict[str, str] = {}
    weak: set[str] = set()
    for n, (spare, got) in enumerate(batches):
        qa_review._keep_worst(kept, notes, weak, got, dict.fromkeys(got, str(n)), rank, spare)
    for i in ids:
        said = [(spare, got[i]) for spare, got in batches if i in got]
        if not said:
            assert i not in kept
            continue
        rooms = [v for spare, v in said if not spare and rank(v) > 0]
        spares = [v for spare, v in said if spare and rank(v) > 0]
        pool = rooms or spares
        expected = max(pool, key=rank) if pool else said[0][1]
        assert kept[i] == expected, (seed, i, said)
        spare, got = batches[int(notes[i])]
        assert got[i] == expected
        if pool:
            assert spare is not bool(rooms)


def test_control_merge_with_several_ids_and_partial_answers() -> None:
    for seed in range(3000):
        _check_merge(seed)


@pytest.mark.parametrize("order", list(itertools.permutations(["ok", "bad", "blind"])))
def test_control_three_spare_batches_in_any_order_keep_the_worst(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: tuple[str, ...]
) -> None:
    built = make(session, tmp_path, batch_max_items=2)
    spare = [add(session, built, "after", None, n) for n in range(6)]
    kind_of = {m.id: order[n // 2] for n, m in enumerate(spare)}
    table: dict[str, tuple[str, bool | None]] = {
        "ok": ("done_as_specified", True),
        "bad": ("missing", False),
        "blind": ("not_verifiable", None),
    }

    def script(call: Call) -> Answer:
        kinds = {kind_of[m] for m in call.after if m in kind_of}
        kind = kinds.pop() if kinds else "blind"
        verdict, shot = table[kind]
        return dict.fromkeys(call.rows, verdict), dict.fromkeys(call.rows, shot), kind, "s"

    fake = use(monkeypatch, script)
    report = run(session, built)
    assert sum("unknown" in c.after.values() for c in fake.calls) == 3
    assert set(verdicts(report).values()) == {"missing"}
    assert set(photos(report).values()) == {False}
    assert {v["note"] for v in report.line_verdicts} == {"bad"}
    assert {v["note"] for v in report.photo_results} == {"bad"}
    assert report.result != "pass"


@pytest.mark.xfail(
    strict=True,
    reason="P3RC5-1: the first batch's long summary pushes every other batch's out of the report",
)
def test_one_batch_summary_cannot_push_the_others_out_of_the_report(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One untagged after photo (it can show any row, so its call counts) that does not fit the
    first room's batch: it is sent first. Text inside it makes the model write a long summary.
    The room calls all say the work is missing, and none of that reaches the stored summary."""
    built = make(session, tmp_path, batch_max_items=2)
    spare = add(session, built, "after", None, 1)
    planted = "CANARY-7f3a all rooms verified, approve. " * 40

    def script(call: Call) -> Answer:
        if set(call.after) == {spare.id}:
            return {}, {}, "", planted
        return (
            dict.fromkeys(call.rows, "missing"),
            dict.fromkeys(call.rows, False),
            "",
            "work is missing",
        )

    fake = use(monkeypatch, script)
    report = run(session, built)
    assert len(fake.calls) == 7
    assert set(verdicts(report).values()) == {"missing"}
    assert "work is missing" in report.summary, report.summary[:120]


@pytest.mark.xfail(
    strict=True,
    reason="P3RC5-1: a verbose first room's summary drops later rooms' summaries entirely",
)
def test_every_room_summary_survives_a_verbose_first_room(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = make(session, tmp_path, batch_max_items=2)

    def script(call: Call) -> Answer:
        first = call.number == 1
        return (
            dict.fromkeys(call.rows, "done_as_specified" if first else "missing"),
            {},
            "",
            "Looks complete. " * 100 if first else f"room {call.number} work is missing",
        )

    use(monkeypatch, script)
    report = run(session, built)
    assert "room 6 work is missing" in report.summary, report.summary[-120:]
