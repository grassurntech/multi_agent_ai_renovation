"""Boxes around what an issue refers to in a photo or video frame (batch 2 design §1).

A model gives a box in its own family's convention; ``model_box_to_fractions`` turns it into
fractions of the image, ``(x1, y1, x2, y2)`` from the top-left, which is what the app stores.
Anything that doesn't check out gives ``None``: a missing box is better than a wrong one.

- Claude: pixel ``[x1, y1, x2, y2]`` in the image as the model saw it, which is smaller than the
  image sent when it exceeds the model's resolution tier (``claude_seen_size``).
- Gemini: ``[ymin, xmin, ymax, xmax]`` scaled 0 to 1000.
- Any other model: no box, because how it resizes images is unknown.
"""

import math
import re
from collections.abc import Sequence
from typing import Literal

Box = tuple[float, float, float, float]  # fractions (x1, y1, x2, y2)
BoxFamily = Literal["claude", "gemini"]
ClaudeTier = Literal["standard", "high"]

OVERSHOOT = 0.02  # an edge this far outside the image is clamped, further drops the box
MIN_SIDE = 0.005
_TIER_LIMITS: dict[ClaudeTier, tuple[int, int]] = {"standard": (1568, 1568), "high": (2576, 4784)}
_PATCH = 28  # Claude's visual token is a 28x28 pixel patch
# Major and minor version; a following date (``-20250514``) is not a minor version.
_CLAUDE_VERSION = re.compile(r"claude-(?:[a-z]+-)?(\d+)(?:[-.](\d{1,2})(?!\d))?")


def box_family(model: str) -> BoxFamily | None:
    """Which box convention ``model`` uses, from its name, whatever the routing."""
    name = model.lower()
    if "claude" in name:
        return "claude"
    if "gemini" in name:
        return "gemini"
    return None


def claude_tier(model: str) -> ClaudeTier:
    """Claude 3.x and 4.0 to 4.6 are the standard resolution tier; later models are high."""
    version = _CLAUDE_VERSION.search(model.lower())
    if version is None:
        return "high"
    major, minor = int(version[1]), int(version[2] or 0)
    return "standard" if (major, minor) <= (4, 6) else "high"


def claude_seen_size(width: int, height: int, tier: ClaudeTier) -> tuple[int, int]:
    """The size Claude resizes an image to before reading it (Anthropic's published rule)."""
    max_edge, max_tokens = _TIER_LIMITS[tier]

    def fits(w: int, h: int) -> bool:
        across, down = math.ceil(w / _PATCH), math.ceil(h / _PATCH)
        return (
            across * _PATCH <= max_edge
            and down * _PATCH <= max_edge
            and across * down <= max_tokens
        )

    if fits(width, height):
        return width, height
    if height > width:
        h, w = claude_seen_size(height, width, tier)
        return w, h
    aspect = width / height
    low, high = 1, width  # low fits, high doesn't
    while low + 1 < high:
        mid = (low + high) // 2
        if fits(mid, max(round(mid / aspect), 1)):
            low = mid
        else:
            high = mid
    return low, max(round(low / aspect), 1)


def check_fractions(raw: Sequence[float] | None) -> Box | None:
    """``raw`` (already fractions, x first) if it is a usable box, clamped to the image."""
    if raw is None or len(raw) != 4:
        return None
    if not all(math.isfinite(v) and -OVERSHOOT <= v <= 1 + OVERSHOOT for v in raw):
        return None
    x1, y1, x2, y2 = (min(max(float(v), 0.0), 1.0) for v in raw)
    if x2 - x1 < MIN_SIDE or y2 - y1 < MIN_SIDE:  # too thin, or inverted
        return None
    return x1, y1, x2, y2


def model_box_to_fractions(
    raw: Sequence[float] | None,
    family: BoxFamily | None,
    sent_size: tuple[int, int] | None,
    model: str,
) -> Box | None:
    """A model's box as fractions of the image sent (``sent_size``), or None.

    ``sent_size`` None means no still image was sent for it (native video), so there is nothing
    to draw a box on.
    """
    if raw is None or len(raw) != 4 or family is None or sent_size is None:
        return None
    if family == "gemini":
        ymin, xmin, ymax, xmax = raw
        return check_fractions([xmin / 1000, ymin / 1000, xmax / 1000, ymax / 1000])
    width, height = claude_seen_size(*sent_size, claude_tier(model))
    x1, y1, x2, y2 = raw
    return check_fractions([x1 / width, y1 / height, x2 / width, y2 / height])


def svg_rect(box: Box) -> dict[str, int]:
    """The box as SVG attributes on a ``0 0 1000 1000`` viewBox."""
    x1, y1, x2, y2 = (round(v * 1000) for v in box)
    return {"x": x1, "y": y1, "width": x2 - x1, "height": y2 - y1}
