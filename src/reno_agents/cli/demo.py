"""Pieces of ``reno demo``: the offline fake model, sample photos and the model-key check.

``DemoLlm`` stands in for every model with ``reno demo --fake``. It never calls a provider: it
reads the request the real services built (the ``MEDIA id=…`` labels for the Assessor, the
``GROUP`` / ``TASK`` / ``ISSUE`` lines for the Planner) and answers with canned issues and lines
built from those ids. The answers then go through the same reconciliation and costing as a real
model's, so the demo shows the whole flow, with no key and no cost. Everything it produces is
labelled "FAKE MODEL" by the CLI.

It lives here, not in ``tests/fakes.py``, because the tests folder isn't part of the package.
"""

import io
import json
import os
import re
from collections.abc import AsyncGenerator, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from PIL import Image, ImageDraw

from reno_agents.agents import assessor, planner
from reno_agents.media.intake import normalize_room

DEMO_DIR = Path("data/local/demo")
DEMO_MARKER = ".reno-demo"  # proves reno made the folder, so it may replace it
DEMO_UNIT_CODE = "DEMO-101"
FAKE_LABEL = "FAKE MODEL"

# --- the fake model -----------------------------------------------------------------------------

_MEDIA_LABEL = re.compile(
    r"^MEDIA id=(?P<id>\S+) room=(?P<room>.+?) kind=(?P<kind>photo|video)(?: t=(?P<t>[0-9.]+)s)?$"
)
# (category, description, severity, est_quantity, quantity_unit, confidence) per room kind.
_Scenario = tuple[str, str, str, str | None, str | None, float]
_SCENARIOS: dict[str, _Scenario] = {
    "Kitchen": (
        "appliance",
        "Dishwasher door seal is torn and the lower rack is rusted through.",
        "major", "1", "each", 0.88,
    ),
    "Bath": (
        "fixture",
        "Vanity top is chipped and the vanity is water-stained.",
        "moderate", "1", "each", 0.81,
    ),
    "Living": (
        "paint",
        "Interior walls are scuffed and marked and need a full repaint.",
        "moderate", "320", "sq_ft", 0.9,
    ),
    "Entry": (
        "hardware",
        "Entry lock is loose and the deadbolt does not latch.",
        "safety", "1", "each", 0.93,
    ),
    "Bedroom": (
        "flooring",
        "Vinyl plank flooring is worn through, with lifted seams near the door.",
        "moderate", "140", "sq_ft", 0.46,
    ),
}  # fmt: skip
_SCENARIO_ORDER = ("Living", "Kitchen", "Bath", "Entry", "Bedroom")
# The room an untagged photo's issue is reported in, per scenario.
_SCENARIO_ROOM = {"Kitchen": "Kitchen", "Bath": "Bath 1", "Living": "Living", "Entry": "Entry",
                  "Bedroom": "Bedroom 1"}  # fmt: skip
_TIER_BY_SEVERITY = {
    "safety": "high",
    "system_level": "high",
    "major": "high",
    "moderate": "medium",
    "minor": "low",
}
_STOPWORDS = frozenset(
    {"and", "the", "with", "for", "old", "new", "from", "not", "does", "need", "needs", "full",
     "install", "replace", "remove", "near", "are", "is"}
)  # fmt: skip


class DemoLlm(BaseLlm):
    """A canned, offline model for ``reno demo --fake``. Never contacts a provider."""

    model: str = "reno-demo-fake"

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        texts = [
            p.text for c in llm_request.contents for p in (c.parts or []) if p.text is not None
        ]
        if any(_MEDIA_LABEL.match(t) for t in texts):
            answer: dict[str, Any] = _assess(texts)
        elif any(t.startswith("Issues found") for t in texts):
            # The assessor's consolidation call (``services.assessment._listing``): "Issues found
            # in this inspection ..." plus, on a re-run, the issues a person kept.
            answer = {"groups": []}  # the demo's rooms never describe the same problem
        elif any(t.startswith("ISSUES (") for t in texts):
            answer = _plan(texts)
        else:
            raise RuntimeError("DemoLlm got a request it does not recognise")
        text = json.dumps(answer)
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text=text)]),
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=0, candidates_token_count=0, total_token_count=0
            ),
        )


def _scenario_key(room: str, index: int) -> str:
    for key in _SCENARIOS:
        if room.startswith(key):
            return key
    return _SCENARIO_ORDER[index % len(_SCENARIO_ORDER)]


def _assess(texts: list[str]) -> dict[str, Any]:
    """One issue per room in the batch, citing every media item of that room."""
    by_room: dict[str, dict[str, float | None]] = {}
    for text in texts:
        match = _MEDIA_LABEL.match(text)
        if match is None:
            continue
        evidence = by_room.setdefault(match["room"], {})
        if match["id"] not in evidence:  # a video's first frame gives its timestamp
            evidence[match["id"]] = float(match["t"]) if match["t"] else None
    issues = []
    for n, (room, evidence) in enumerate(by_room.items(), start=1):
        key = _scenario_key(room, n - 1)
        category, description, severity, qty, unit, confidence = _SCENARIOS[key]
        issues.append(
            {
                "ref": f"r{n}",
                "room": room if room != "unknown" else _SCENARIO_ROOM[key],
                "category": category,
                "description": description,
                "severity": severity,
                "est_quantity": qty,
                "quantity_unit": unit,
                "confidence": confidence,
                "evidence": [{"media_id": mid, "ts_s": ts} for mid, ts in evidence.items()],
            }
        )
    return {"issues": issues}


def _rows(texts: list[str], prefix: str) -> list[list[str]]:
    rows = []
    for text in texts:
        for line in text.splitlines():
            if line.startswith(prefix):
                rows.append([cell.strip() for cell in line[len(prefix) :].split(" | ")])
    return rows


def _words(*texts: str) -> set[str]:
    out = set()
    for word in re.findall(r"[a-z0-9]+", " ".join(texts).casefold()):
        if len(word) < 3 or word in _STOPWORDS:
            continue
        out.add(word[:-1] if len(word) > 3 and word.endswith("s") else word)
    return out


def _plan(texts: list[str]) -> dict[str, Any]:
    """One line per issue: the best-matching group and labor task by words, or procurement."""
    groups = [row for row in _rows(texts, "GROUP ") if len(row) >= 4]
    tasks = [row for row in _rows(texts, "TASK ") if len(row) >= 4]
    lines = []
    for row in _rows(texts, "ISSUE "):
        if len(row) < 6:
            continue
        issue_id, _room, category, severity, quantity = row[:5]
        description = " | ".join(row[5:])
        context = _words(category, description)
        candidates = [g for g in groups if g[1].casefold() == category.casefold()]
        scored = sorted(
            candidates, key=lambda g: len(_words(g[2]) & context), reverse=True
        )  # stable: ties keep the message's order
        group = None
        if len(candidates) == 1 or (scored and _words(scored[0][2]) & context):
            group = scored[0]
        task = None
        if group is not None:
            task_context = context | _words(group[1], group[2])
            ranked = sorted(tasks, key=lambda t: len(_words(t[3]) & task_context), reverse=True)
            if ranked and _words(ranked[0][3]) & task_context:
                task = ranked[0]
        qty, _, qty_unit = quantity.partition(" ")
        if quantity == "unknown" or not qty_unit:
            qty, qty_unit = "1", group[3] if group is not None else "each"
        lines.append(
            {
                "issue_id": issue_id,
                "description": description[:300],
                "tier": _TIER_BY_SEVERITY.get(severity, "high"),
                "substitution_group": group[0] if group is not None else None,
                "procurement_note": None
                if group is not None
                else "No approved group fits: source a suitable item for this issue.",
                "task_code": task[0] if task is not None else None,
                "measured_qty": qty,
                "qty_unit": qty_unit,
            }
        )
    return {"lines": lines}


@contextmanager
def fake_models(llm: BaseLlm | None = None) -> Iterator[BaseLlm]:
    """Within the block, the Assessor and Planner are built on ``llm`` (a ``DemoLlm``).

    It swaps each agent module's ``build_model`` and always puts the original back, so nothing
    in the block can reach a real provider. Meant for the one-shot ``reno`` process.
    """
    fake = llm if llm is not None else DemoLlm()

    def build(_name: str) -> str | BaseLlm:
        return fake

    attr = "build_model"
    modules = (assessor, planner)
    saved = [getattr(module, attr) for module in modules]
    for module in modules:
        setattr(module, attr, build)
    try:
        yield fake
    finally:
        for module, original in zip(modules, saved, strict=True):
            setattr(module, attr, original)


# --- model keys ---------------------------------------------------------------------------------

GEMINI_KEYS = ("GOOGLE_API_KEY", "GEMINI_API_KEY")
# LiteLLM providers whose key variable we know. Others (and local servers) aren't checked here:
# LiteLLM reports their configuration itself.
PROVIDER_KEYS = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "groq": "GROQ_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}


def _is_set(name: str) -> bool:
    return bool(os.environ.get(name, "").strip())


def missing_key_vars(models: Iterable[str]) -> list[str]:
    """The environment variables still needed to call ``models``, in order, without repeats.

    A Gemini name (no ``/``) needs ``GOOGLE_API_KEY`` (or ``GEMINI_API_KEY``), unless Vertex AI
    is on (``GOOGLE_GENAI_USE_VERTEXAI``). A ``provider/model`` name needs that provider's key
    when the provider is one we know.
    """
    missing: list[str] = []
    for name in models:
        if "/" not in name:
            vertex = os.environ.get("GOOGLE_GENAI_USE_VERTEXAI", "").strip().casefold()
            needed = (
                None
                if vertex in {"1", "true"} or any(map(_is_set, GEMINI_KEYS))
                else (GEMINI_KEYS[0])
            )
        else:
            var = PROVIDER_KEYS.get(name.split("/", 1)[0].casefold())
            needed = var if var is not None and not _is_set(var) else None
        if needed is not None and needed not in missing:
            missing.append(needed)
    return missing


# --- photos -------------------------------------------------------------------------------------

# Sample rooms for a demo without --photos: (room, background, accent).
_SAMPLE_ROOMS = (
    ("Kitchen", (196, 180, 150), (90, 90, 96)),
    ("Bath 1", (176, 200, 210), (240, 240, 236)),
    ("Living", (214, 206, 190), (120, 100, 80)),
    ("Entry", (160, 150, 140), (60, 60, 64)),
    ("Bedroom 1", (190, 196, 214), (150, 120, 96)),
)
_ROOM_ALIASES = {"bath": "Bath 1", "bathroom": "Bath 1", "bedroom": "Bedroom 1"}


def write_sample_photos(folder: Path) -> list[tuple[Path, str | None]]:
    """Draw one simple, clearly synthetic JPEG per sample room into ``folder``."""
    folder.mkdir(parents=True, exist_ok=True)
    out: list[tuple[Path, str | None]] = []
    for n, (room, background, accent) in enumerate(_SAMPLE_ROOMS, start=1):
        img = Image.new("RGB", (640, 480), background)
        draw = ImageDraw.Draw(img)
        draw.rectangle((0, 360, 640, 480), fill=accent)  # floor
        draw.rectangle((80 + n * 40, 120, 260 + n * 40, 360), outline=accent, width=6)
        draw.text((24, 24), f"DEMO PHOTO {n}: {room} (synthetic)", fill=(20, 20, 20))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        path = folder / f"{n:02d}-{room.lower().replace(' ', '-')}.jpg"
        path.write_bytes(buf.getvalue())
        out.append((path, room))
    return out


def room_hint(path: Path, root: Path) -> str | None:
    """A room from the file's folder name or file name (``Kitchen/1.jpg``, ``bath-2.jpg``)."""
    candidates = [path.parent.name] if path.parent != root else []
    candidates += [path.stem, re.sub(r"[\s_\-]*\d+$", "", path.stem)]
    for candidate in candidates:
        alias = _ROOM_ALIASES.get(candidate.strip().casefold())
        if alias is not None:
            return alias
        room = normalize_room(candidate)
        if room is not None and room != "Other":
            return room
    return None


def photos_in(folder: Path) -> list[tuple[Path, str | None]]:
    """Every non-hidden file under ``folder`` (sorted), each with its room hint."""
    files = sorted(
        p
        for p in folder.rglob("*")
        if p.is_file() and not any(part.startswith(".") for part in p.relative_to(folder).parts)
    )
    return [(p, room_hint(p, folder)) for p in files]
