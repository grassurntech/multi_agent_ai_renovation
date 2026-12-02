"""Shared helpers for the P3 re-check functional QA of the core (tests/qa/test_p3rc_fcore_*.py).

A stateless offline model (``RcLlm``) that answers every agent from the request text, so many
units can run through one worker in any order; a migrated SQLite file database; and a small driver
that moves a unit through its whole lifecycle the way the web app's services do.
"""

import asyncio
import io
import json
import os
import re
from collections.abc import AsyncGenerator, Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from PIL import Image
from sqlalchemy import Engine

from reno_agents.agents import assessor as assessor_agent
from reno_agents.agents import coordinator as coordinator_agent
from reno_agents.agents import planner as planner_agent
from reno_agents.agents import qa as qa_agent
from reno_agents.cli.demo import DemoLlm
from reno_agents.config import Settings
from reno_agents.jobs import worker

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"


def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_") or name in (
            "GOOGLE_API_KEY",
            "GEMINI_API_KEY",
            "GOOGLE_GENAI_USE_VERTEXAI",
        ):
            monkeypatch.delenv(name)


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": f"sqlite:///{tmp_path / 'reno.sqlite3'}",
        "media_root": tmp_path / "media",
        "inventory_csv": SAMPLE / "inventory.csv",
        "labor_csv": SAMPLE / "labor_rates.csv",
        "tier_rules_path": REPO / "config" / "tier_rules.toml",
        "assessor_model": "gemini-assessor-test",
        "planner_model": "gemini-planner-test",
        "coordinator_model": "gemini-coordinator-test",
        "qa_model": "gemini-qa-test",
        "video_mode": "native",
    }
    values.update(overrides)
    return Settings(**values)


def migrate(settings: Settings) -> None:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", settings.database_url)
    command.upgrade(cfg, "head")


def jpeg(colour: tuple[int, int, int], size: tuple[int, int] = (64, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, colour).save(buf, format="JPEG")
    return buf.getvalue()


def tint(i: int) -> bytes:
    return jpeg((i * 7 % 256, i * 13 % 256, i * 29 % 256), (16 + i % 5, 16 + i % 7))


class RcLlm(BaseLlm):
    """Answers the assessor, consolidator, planner, QA and coordinator from the request text."""

    model: str = "rc-fake"
    delay: float = 0.0
    qa_verdict: str = "done_as_specified"
    calls: list[str] = []
    locked_during: list[str] = []
    db_path: str = ""

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        texts = [
            p.text for c in llm_request.contents for p in (c.parts or []) if p.text is not None
        ]
        if self.db_path:
            self._probe(texts)
        if self.delay:
            await asyncio.sleep(self.delay)
        if any(t.startswith("UNIT code=") and "Approved scope lines" in t for t in texts):
            self.calls.append("qa")
            body = "\n".join(texts)
            lines = re.findall(r"^LINE (\S+) \|", body, flags=re.M)
            issues = re.findall(r"^ISSUE (\S+) \|", body, flags=re.M)
            answer: dict[str, Any] = {
                "lines": [{"line_id": i, "verdict": self.qa_verdict, "note": ""} for i in lines],
                "photos": [
                    {"issue_id": i, "resolved_as_planned": True, "note": ""} for i in issues
                ],
                "summary": "fine",
            }
            yield _response(answer)
            return
        if any(t.startswith("FACTS (JSON)") for t in texts):
            self.calls.append("daily")
            yield _response({"highlights": "Work is on schedule.", "watch_units": []})
            return
        self.calls.append("demo")
        async for r in DemoLlm().generate_content_async(llm_request, stream):
            yield r

    def _probe(self, texts: list[str]) -> None:
        """Note when another connection can not take SQLite's write lock: the worker's session
        holds it across this model call."""
        import sqlite3

        con = sqlite3.connect(self.db_path, timeout=0, isolation_level=None)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("ROLLBACK")
        except sqlite3.OperationalError:
            self.locked_during.append(texts[0][:30] if texts else "?")
        finally:
            con.close()


def _response(answer: dict[str, Any]) -> LlmResponse:
    return LlmResponse(
        content=types.Content(role="model", parts=[types.Part(text=json.dumps(answer))])
    )


def install_llm(monkeypatch: pytest.MonkeyPatch, llm: BaseLlm) -> BaseLlm:
    for module in (assessor_agent, planner_agent, coordinator_agent, qa_agent):
        monkeypatch.setattr(module, "build_model", lambda _name, llm=llm: llm)
    return llm


def engines(settings: Settings) -> Iterator[Engine]:  # pragma: no cover - documentation only
    yield worker.make_worker_engine(settings.database_url)


TODAY = date(2026, 11, 2)  # a Monday
