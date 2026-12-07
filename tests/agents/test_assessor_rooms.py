"""The Assessor is told the app's room list, so a room it infers survives ``normalize_room``."""

from reno_agents.agents.assessor import ASSESSOR_INSTRUCTION
from reno_agents.media.intake import ROOMS


def test_assessor_instruction_lists_every_room() -> None:
    for room in ROOMS:
        assert room in ASSESSOR_INSTRUCTION


def test_assessor_instruction_has_no_adk_placeholders() -> None:
    assert "{" not in ASSESSOR_INSTRUCTION and "}" not in ASSESSOR_INSTRUCTION
