"""Every agent's output schema must be convertible for Gemini.

ADK passes ``output_schema`` to Gemini through google-genai, whose ``Schema`` refuses JSON-schema
keywords it doesn't know (for example ``exclusiveMinimum``, which pydantic writes for
``Field(gt=0)``). Fake-model tests never build that schema, so a bad field would only fail with a
live Gemini call. This builds it offline: no network, no key (the client key is a placeholder).
"""

import pytest
from google import genai
from google.adk.agents import LlmAgent
from google.genai import _transformers

from reno_agents.agents.assessor import build_assessor_agent, build_consolidator_agent
from reno_agents.agents.coordinator import build_summary_agent
from reno_agents.agents.planner import build_planner_agent
from reno_agents.agents.qa import build_qa_agent

BUILDERS = [
    build_assessor_agent,
    build_consolidator_agent,
    build_planner_agent,
    build_summary_agent,
    build_qa_agent,
]


@pytest.mark.parametrize("build", BUILDERS, ids=lambda b: b.__name__)
def test_output_schema_converts_for_gemini(build: object) -> None:
    agent = build("gemini-test")  # type: ignore[operator]
    assert isinstance(agent, LlmAgent) and agent.output_schema is not None
    client = genai.Client(api_key="placeholder-not-a-real-key")  # constructing calls nothing
    _transformers.t_schema(client, agent.output_schema)
