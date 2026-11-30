"""Shared test doubles for the agents. The default test run never calls a real model.

Import from tests as ``from fakes import FakeLlm, assert_has_preamble`` (``tests/`` is on
``sys.path`` because ``tests/conftest.py`` lives there).
"""

from collections.abc import AsyncGenerator
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import Field

from reno_agents.agents.runtime import SAFETY_PREAMBLE


class FakeLlm(BaseLlm):
    """Returns canned text responses in order and records every request it receives.

    ``FakeLlm(['{"value": 3}', ...])``. Each call consumes one response; running out fails the
    test loudly instead of silently re-using an answer.
    """

    model: str = "fake-llm"
    responses: list[str] = Field(default_factory=list)
    requests: list[LlmRequest] = Field(default_factory=list)

    def __init__(self, responses: list[str] | None = None, **kwargs: Any) -> None:
        super().__init__(responses=list(responses or []), **kwargs)

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        self.requests.append(llm_request)
        if not self.responses:
            raise AssertionError(
                f"FakeLlm ran out of responses after {len(self.requests) - 1} call(s)"
            )
        text = self.responses.pop(0)
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]))


def request_texts(request: LlmRequest) -> list[str]:
    """Every text part the model was sent in one request, in order (system instruction excluded)."""
    return [p.text for c in request.contents for p in (c.parts or []) if p.text is not None]


def assert_has_preamble(agent: LlmAgent) -> None:
    """Every agent instruction must start with SAFETY_PREAMBLE (photo/video/note text is data)."""
    instruction = agent.instruction
    assert isinstance(instruction, str), (
        f"agent {agent.name!r} instruction must be a plain string starting with SAFETY_PREAMBLE"
    )
    assert instruction.startswith(SAFETY_PREAMBLE), (
        f"agent {agent.name!r} instruction does not start with SAFETY_PREAMBLE"
    )
