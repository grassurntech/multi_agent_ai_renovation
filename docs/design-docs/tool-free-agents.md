# Tool-free agents, reconciled by code

**Status:** Accepted · **Date:** 2026-12-01 · **Last updated:** 2026-12-08 · **Phase:** 2, 3

## Decision
Each of the four agents is an ADK `LlmAgent` that makes **one structured-output call with no tools**. A service module gathers what the agent needs from the database and inventory, calls it, validates the answer with Pydantic (one retry with the error appended), then **reconciles it against the database** before anything is stored.

## Why
- **Per-agent model choice is a requirement.** ADK documents that `output_schema` with `tools` only works on models that support both; others fall back to a `set_model_response` tool that "may not work reliably". Tool-free calls work the same on Gemini and on LiteLLM providers.
- **A model can't act, only answer.** With no tools there is nothing to hijack: injected text in a photo or note can at worst change a judgement, which code then bounds.
- **Numbers stay in code** (core belief 1). The Planner is shown substitution groups and labor task codes, never SKUs or prices; code picks items (`Catalog.pick`) and prices lines (`line_cost`).

## What reconciliation means per agent
| Agent | Model supplies | Code enforces |
|-------|----------------|---------------|
| Assessor | Issues with media citations, an optional box per citation, and a mark on what the unit's note covers | Evidence must be in the batch; video timestamps within the clip; issues with no valid evidence dropped; room forced to the media's tag; a bad or unplaceable box is dropped and the evidence kept; ignored rooms, categories and marked findings are left out visibly, never a safety or system-level one; the mark counts only when the unit has a note |
| Planner | Group, task code, quantity per issue | Unknown issue ids dropped; tier floored by severity; unknown group → procurement needed; unit mismatch / missing labor flagged; every issue gets a line |
| Coordinator | A highlights paragraph only | All figures rendered by code; unknown watch-list codes dropped; highlight sentences with links, addresses or figures not in the facts dropped; fixed text if the model fails |
| QA | A verdict per line, a judgement per issue | Verdicts keyed to approved lines only (missing → not verifiable); counted only from a call that carried after media able to show the row (its room, or no room); across batches the more cautious verifiable answer wins; swaps only from the PM's record; outcome from `qa_outcome` |

## Consequences
- Every instruction starts with `SAFETY_PREAMBLE`; facts and examples go in message parts, never instructions (ADK fills `{name}` in instructions from state).
- **Output schemas must convert for Gemini.** google-genai refuses JSON-schema keywords it doesn't know, so no `gt`/`lt` on schema fields (pydantic writes them as `exclusiveMinimum`/`exclusiveMaximum`); services enforce positivity when they reconcile. `tests/agents/test_gemini_schemas.py` builds each schema offline.
- Untrusted text is kept on one line with no column separators before it reaches a model.
- **QA re-runs:** a re-run from `qa_review` marks the earlier pending report `superseded`, so exactly one report is pending for the reviewer.
- Cost: context is prepared in code, so prompts are longer than a tool-calling design. QA and the Assessor call the model once per media batch (QA groups by room). A batch of untagged media only fills gaps: it never outranks a room's own verifiable answer.
- Code cannot judge free text: an instruction with no link or figure can still reach the daily email (TD-023).
