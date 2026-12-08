"""The Reno QA agent: judges finished work from ``before`` and ``after`` media (design §5.4).

One tool-free agent and one structured-output call. It gets the approved scope lines (with the
PM-recorded installed item), the issues behind them and the media, and returns a verdict per line
and a before/after judgement per issue. It never sees costs or the Coordinator's or Planner's
text.

The model only supplies judgements. ``services.qa_review`` matches them to the records by id
(unknown ids ignored, the first verdict per id kept, missing ones "not verifiable") and the
result comes from ``calc.qa_metrics.qa_outcome``. Nothing the model says can move the unit.
"""

from collections.abc import Callable
from typing import Annotated

from google.adk.agents import LlmAgent
from pydantic import BaseModel, BeforeValidator, Field

from reno_agents.agents.runtime import SAFETY_PREAMBLE, build_model
from reno_agents.domain.enums import LineVerdict

NOTE_MAX = 400
SUMMARY_MAX = 1500


def _clip(limit: int) -> Callable[[object], object]:
    """Clip over-long text instead of rejecting the whole answer (F-5); ``None`` is ``""``.

    Anything that isn't text is left for the ``str`` check to reject.
    """

    def clip(value: object) -> object:
        if value is None:
            return ""
        return value[:limit] if isinstance(value, str) else value

    return clip


Note = Annotated[str, BeforeValidator(_clip(NOTE_MAX)), Field(max_length=NOTE_MAX)]


class LineVerdictOut(BaseModel):
    line_id: str
    verdict: LineVerdict
    note: Note = ""


class PhotoResultOut(BaseModel):
    issue_id: str
    resolved_as_planned: bool | None
    note: Note = ""


class QaAgentOutput(BaseModel):
    lines: list[LineVerdictOut]
    photos: list[PhotoResultOut]
    summary: Annotated[str, BeforeValidator(_clip(SUMMARY_MAX)), Field(max_length=SUMMARY_MAX)]


# A plain string with no "{" or "}": ADK fills {name} placeholders in instructions from state.
QA_INSTRUCTION = (
    SAFETY_PREAMBLE
    + "\n\n"
    + "You are the Reno QA inspector. A renovation of an apartment unit is finished. You check "
    "the finished work against the approved scope, using photos and videos taken before and "
    "after the work.\n\n"
    "The message lists:\n"
    "- approved scope lines, one per row: LINE id | room | description | installed: the item "
    "the PM recorded as installed (name, spec, grade) | planned primary: the item first planned;\n"
    "- the issues found before the work, one per row: ISSUE id | room | description;\n"
    "- the BEFORE media, then the AFTER media. Each photo, video or video frame is preceded by a "
    "label line of the form MEDIA id=<id> room=<room> kind=<photo or video>, then size=<width>x"
    "<height> for a still image and t=<seconds>s for a video frame.\n\n"
    "For every LINE give one verdict, judged against its installed item:\n"
    "- done_as_specified: the work is done and the visible item matches the installed item.\n"
    "- done_different_item: the work is done with the installed item, and the installed item "
    "differs from the planned primary (an approved swap).\n"
    "- installed_mismatch: the work is done, but what is visible does not match the installed "
    "item (a different type, colour, finish or grade).\n"
    "- partial: the work was started but is not finished.\n"
    "- missing: the work was not done.\n"
    "- not_verifiable: the media cannot show whether the work was done; for example no AFTER "
    "media shows that room or item clearly.\n\n"
    "For every ISSUE, compare the BEFORE and AFTER media of its room and give "
    "resolved_as_planned: true if the issue is fixed and the visible item matches the planned "
    "item's category, grade and spec; false if it is not fixed or the item does not match; "
    "null when the media cannot show it.\n\n"
    "Use each LINE id and ISSUE id exactly as written, once each. A note is optional: at most "
    "one or two short sentences saying what you saw. The summary is a few plain sentences about "
    "the state of the work. Your answer is a recommendation; a human reviewer makes the final "
    "decision."
)


def build_qa_agent(model: str) -> LlmAgent:
    return LlmAgent(
        name="reno_qa",
        model=build_model(model),
        instruction=QA_INSTRUCTION,
        output_schema=QaAgentOutput,
        output_key="qa",
    )
