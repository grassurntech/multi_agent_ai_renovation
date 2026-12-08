"""The Assessor is asked for a box in its model's own convention, and never about belongings."""

from decimal import Decimal

import pytest

from reno_agents.agents.assessor import (
    EvidenceOut,
    assessor_instruction,
    build_assessor_agent,
)

MODELS = ("anthropic/claude-opus-5-5", "gemini-pro-latest", "openai/gpt-5")


def test_instruction_by_family() -> None:
    assert "pixels" in assessor_instruction("anthropic/claude-opus-5-5")
    assert "size=" in assessor_instruction("anthropic/claude-opus-5-5")
    assert "0 to 1000" in assessor_instruction("gemini-pro-latest")
    assert "pixels" not in assessor_instruction("gemini-pro-latest")
    assert "always null" in assessor_instruction("openai/gpt-5")
    for model in MODELS:
        text = assessor_instruction(model)
        assert "{" not in text and "}" not in text
        assert "furniture" in text and "the defect itself" in text


@pytest.mark.parametrize("model", MODELS[1:])
def test_the_agent_is_built_with_its_models_instruction(model: str) -> None:
    assert build_assessor_agent(model).instruction == assessor_instruction(model)


def test_evidence_box_is_optional() -> None:
    assert EvidenceOut(media_id="m1").box is None
    assert EvidenceOut(media_id="m1", box=[1, 2, 3, 4]).box == [1.0, 2.0, 3.0, 4.0]


@pytest.mark.parametrize("box", ["top left", {"x1": 1, "y1": 2}, [[1, 2, 3, 4]], ["a", 1, 2, 3], 7])
def test_a_malformed_box_does_not_reject_the_answer(box: object) -> None:
    assert EvidenceOut.model_validate({"media_id": "m1", "box": box}).box is None


@pytest.mark.parametrize("huge", [10**400, -(10**400), Decimal("1e400000")])
def test_a_number_too_big_for_a_float_does_not_reject_the_answer(huge: object) -> None:
    assert EvidenceOut.model_validate({"media_id": "m1", "box": [huge, 1, 2, 3]}).box is None
