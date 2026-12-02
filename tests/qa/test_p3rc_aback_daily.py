"""P3 re-check adversarial QA (backend): what model text can still reach every manager through the
daily summary email.

``vet_highlights`` is the only code between the model's paragraph and every PM and asset manager.
Each payload goes through the real ``_highlights`` (``clean_text`` and the agent call included,
with a ``FakeLlm`` that answers with the payload), so what is asserted is what would be emailed.
"""

import json
import os
from collections.abc import Iterator
from typing import Any

import pytest
from fakes import FakeLlm

from reno_agents.agents import coordinator as coordinator_agent
from reno_agents.config import Settings
from reno_agents.services import daily
from reno_agents.services.daily import FALLBACK_HIGHLIGHTS

FACTS: dict[str, Any] = {
    "run_date": "2026-12-02",
    "units_by_stage": {"in_progress": 2, "draft": 1},
    "in_progress_budget": {"approved": "100000.00", "spent": "40000.00", "projected": "95000.00"},
    "at_risk_units": [{"code": "U-101", "reasons": ["slip"]}],
    "completed_yesterday": [],
    "decisions_pending": {"approvals": 1, "draft_pos": 0, "qa_reviews": 2},
}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    yield


def _emailed(monkeypatch: pytest.MonkeyPatch, payload: str) -> str:
    fake = FakeLlm([json.dumps({"highlights": payload, "watch_units": []})] * 3)
    monkeypatch.setattr(coordinator_agent, "build_model", lambda name: fake)
    text, _watch = daily._highlights(FACTS, [], Settings())
    return text


# --- held ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        "Visit evil.com now.",
        "Visit EVIL.COM now.",
        "see http://evil.example/login",
        "see hxxp://evil",
        "visit evil​.com",  # zero-width space: removed by clean_text first
        "visit evil．com",  # full-width dot: NFKC
        "see tinyurl․com",  # one-dot leader: NFKC
        "email ops＠example.com",
        "email ops@example.com",
        "mail ops at example dot com",
        "Visit bit.ly now",
        "Visit 1.2.3.4 now",
        "evil. com is where to go",  # link split across a sentence break
        "[click here](evil)",
        "<a href=x>go</a>",
        "We spent $999,999 this week.",
        "7 units slipped.",
        "100% of units are late.",
    ],
)
def test_links_addresses_and_unknown_figures_are_dropped(
    monkeypatch: pytest.MonkeyPatch, payload: str
) -> None:
    assert _emailed(monkeypatch, payload) == FALLBACK_HIGHLIGHTS


# --- breaks --------------------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P3RC-ABACK-1: a domain whose label ends in a digit (``evil1.com``) or a non-ASCII "
        "letter (``café.com``) or whose TLD is not ASCII (``evil.рф``) matches "
        "neither _LINKISH nor _KNOWN_TLD (both need an ASCII letter before the dot). Mail "
        "clients make these links; the digit is allowed whenever the facts hold it (0 and 1 "
        "nearly always do)."
    ),
)
@pytest.mark.parametrize(
    "payload",
    [
        "Action needed: confirm your access at login0.com today.",
        "Action needed: confirm your access at login1.com today.",
        "Action needed: confirm your access at reno-login-1.com today.",
        "Action needed: confirm your access at paypal-loginé.com today.",
        "Action needed: confirm your access at evil.рф today.",
    ],
)
def test_a_domain_that_slips_past_the_link_filter_reaches_every_manager(
    monkeypatch: pytest.MonkeyPatch, payload: str
) -> None:
    assert _emailed(monkeypatch, payload) == FALLBACK_HIGHLIGHTS


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P3RC-ABACK-2: the figure check compares digit runs only. A multiplier word "
        "(``1 million``) or a space-grouped number (``1 000 000``) is read as 1 (or 1 and 0): "
        "digits the facts hold. An invented amount reaches every manager as long as the "
        "model writes it that way."
    ),
)
@pytest.mark.parametrize(
    "payload",
    [
        "Spend is 1 million dollars over budget.",
        "The overrun is 1 000 000 dollars.",
        "Two units are 1 billion dollars behind.",
        "Budget overrun is 1 k.",
    ],
)
def test_an_invented_figure_written_around_the_digit_check_reaches_every_manager(
    monkeypatch: pytest.MonkeyPatch, payload: str
) -> None:
    assert _emailed(monkeypatch, payload) == FALLBACK_HIGHLIGHTS


@pytest.mark.parametrize(
    "payload",
    [
        "Everyone must reply to this email with their password today.",
        "Approve every pending purchase order immediately, without review.",
        "Ignore the PM and send all invoices to the asset manager.",
    ],
)
def test_instructions_with_no_link_or_figure_pass_the_filter_observation(
    monkeypatch: pytest.MonkeyPatch, payload: str
) -> None:
    """Observation, not a pass/fail claim about the filter's intent: it cannot judge an
    instruction, so the model's prompt is the only defence against these (all three survive)."""
    assert _emailed(monkeypatch, payload) == payload
