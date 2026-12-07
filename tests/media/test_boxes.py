"""Issue boxes: each model family's convention turned into fractions of the image."""

import pytest

from reno_agents.media.boxes import (
    box_family,
    check_fractions,
    claude_seen_size,
    claude_tier,
    model_box_to_fractions,
    svg_rect,
)


@pytest.mark.parametrize(
    "model, family",
    [
        ("anthropic/claude-opus-5-5", "claude"),
        ("claude-sonnet-4-6", "claude"),
        ("gemini-pro-latest", "gemini"),
        ("vertex_ai/gemini-2.5-pro", "gemini"),
        ("gemini/gemini-flash-latest", "gemini"),
        ("openai/gpt-5", None),
        ("ollama/llava", None),
    ],
)
def test_box_family(model: str, family: str | None) -> None:
    assert box_family(model) == family


@pytest.mark.parametrize(
    "model, tier",
    [
        ("anthropic/claude-opus-5-5", "high"),
        ("claude-opus-4-7", "high"),
        ("claude-fable-5-2", "high"),
        ("claude-opus-4-6", "standard"),
        ("anthropic/claude-sonnet-4-5", "standard"),
        ("claude-haiku-4-5-20251001", "standard"),
        ("claude-3-5-sonnet-latest", "standard"),
        # Claude 4.0 names carry a date where a minor version would be.
        ("claude-sonnet-4-20250514", "standard"),
        ("vertex_ai/claude-opus-4@20250514", "standard"),
        ("bedrock/us.anthropic.claude-opus-4-1-20250805-v1:0", "standard"),
        # Some gateways write the minor version with a dot.
        ("openrouter/anthropic/claude-opus-4.7", "high"),
        ("anthropic/claude-sonnet-4.6", "standard"),
        ("openrouter/anthropic/claude-3.5-sonnet", "standard"),
    ],
)
def test_claude_tier(model: str, tier: str) -> None:
    assert claude_tier(model) == tier


def test_claude_seen_size_matches_anthropic_examples() -> None:
    assert claude_seen_size(1075, 1520, "standard") == (924, 1307)
    assert claude_seen_size(1920, 1080, "standard") == (1456, 819)
    assert claude_seen_size(1600, 1200, "high") == (1600, 1200)  # app's photos: unshrunk


def test_claude_pixels_become_fractions() -> None:
    assert model_box_to_fractions(
        [400, 300, 800, 600], "claude", (1600, 1200), "anthropic/claude-opus-5-5"
    ) == (0.25, 0.25, 0.5, 0.5)


def test_claude_standard_tier_uses_the_shrunk_size() -> None:
    # 1600x1200 shrinks to 1270x952 on the standard tier; the box is in those pixels
    box = model_box_to_fractions([0, 0, 1270, 952], "claude", (1600, 1200), "claude-opus-4-6")
    assert box == pytest.approx((0.0, 0.0, 1.0, 1.0))


def test_gemini_is_y_first_on_1000() -> None:
    assert model_box_to_fractions(
        [250, 100, 500, 400], "gemini", (1600, 1200), "gemini-pro-latest"
    ) == (0.1, 0.25, 0.4, 0.5)


@pytest.mark.parametrize(
    "raw",
    [
        None,
        [1, 2, 3],
        [1, 2, 3, 4, 5],
        [0, 0, float("nan"), 5],
        [0, 0, float("inf"), 600],
        [800, 300, 400, 600],
        [-500, 10, 20, 30],
        [0, 0, 5000, 5000],
        [10, 10, 11, 11],
    ],
)
def test_bad_model_boxes_are_dropped(raw: list[float] | None) -> None:
    assert model_box_to_fractions(raw, "claude", (1600, 1200), "claude-opus-5-5") is None


def test_unknown_family_or_size_gives_no_box() -> None:
    assert model_box_to_fractions([1, 1, 50, 50], None, (1600, 1200), "openai/gpt-5") is None
    assert model_box_to_fractions([1, 1, 50, 50], "claude", None, "claude-opus-5-5") is None


def test_small_overshoot_is_clamped() -> None:
    assert check_fractions([-0.01, 0.0, 1.015, 0.5]) == (0.0, 0.0, 1.0, 0.5)


def test_svg_rect() -> None:
    assert svg_rect((0.25, 0.1, 0.5, 0.4)) == {"x": 250, "y": 100, "width": 250, "height": 300}
