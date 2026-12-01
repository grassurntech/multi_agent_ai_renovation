"""``adk_apps/``: the ``adk web`` playground exposes each agent as ``root_agent`` (Task 7A)."""

import importlib.util
import os
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest
from fakes import assert_has_preamble
from google.adk.agents import LlmAgent

from reno_agents.config import get_settings

ADK_APPS = Path(__file__).resolve().parents[1] / "adk_apps"
APPS = {"assessor": "reno_assessor", "planner": "planner"}


@pytest.fixture(autouse=True)
def _fresh_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _load(app: str) -> ModuleType:
    path = ADK_APPS / app / "agent.py"
    spec = importlib.util.spec_from_file_location(f"adk_app_{app}_agent", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("app", "agent_name"), sorted(APPS.items()))
def test_adk_apps_expose_root_agent_with_preamble(app: str, agent_name: str) -> None:
    root_agent = _load(app).root_agent
    assert isinstance(root_agent, LlmAgent)
    assert root_agent.name == agent_name
    assert root_agent.tools == []
    assert_has_preamble(root_agent)


def test_adk_apps_follow_the_model_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RENO_ASSESSOR_MODEL", "gemini-assessor-playground")
    monkeypatch.setenv("RENO_PLANNER_MODEL", "gemini-planner-playground")
    assert _load("assessor").root_agent.model == "gemini-assessor-playground"
    assert _load("planner").root_agent.model == "gemini-planner-playground"


def test_adk_apps_are_packages_adk_web_can_load() -> None:
    for app in APPS:
        init = (ADK_APPS / app / "__init__.py").read_text(encoding="utf-8")
        assert "from . import agent" in init
    readme = (ADK_APPS / "README.md").read_text(encoding="utf-8")
    assert "not reconciled" in readme and "adk web adk_apps" in readme


def test_adk_web_loader_finds_both_apps() -> None:
    from google.adk.cli.utils.agent_loader import AgentLoader

    loader = AgentLoader(str(ADK_APPS))
    assert loader.list_agents() == sorted(APPS)
    for app, agent_name in APPS.items():
        assert loader.load_agent(app).name == agent_name
