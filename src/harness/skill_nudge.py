"""Optional prompt coaching that tells the inference agent to call the Skill tool.

**Off by default**, deliberately. The nudge ("Before answering, use the
brainstorming skill to plan your approach.") and the worked examples turn skill
invocation into an instruction-following result rather than a property of the
model — which is the very thing these runs measure: how often a base model
reaches for a skill on its own, and how that changes after fine-tuning. Leaving
the coaching on would mask exactly the gap the fine-tune is meant to close.

It also was not applied evenly. The text lived inside ``build_opencode_options``
and was appended unconditionally, while ``build_claudecode_options`` appended
nothing, so opencode and claude runs could not be compared on skill-invocation
rate at all. Both builders now take it from here, so the knob means the same
thing on either harness.

``EVOSKILL_SKILL_NUDGE``:
  ``0`` / unset  no coaching (default)
  ``1`` / ``nudge``    the one-line instruction
  ``fewshot``          the instruction plus four worked Skill examples

Nothing is emitted in ``inject`` skill mode regardless: there is no Skill tool
to call, and the example skills named below may not exist in the run's library.
Callers gate on ``exposes_skill_tool()`` for that.

Set ``EVOSKILL_SKILL_NUDGE=1`` to reproduce runs collected before this flag
existed (skill_v1 / skill_v2 traces, and every opencode run up to 2026-11-19),
which all had the one-line nudge on.
"""
from __future__ import annotations

import os
from typing import Literal

NudgeMode = Literal["off", "nudge", "fewshot"]

NUDGE = "\n\nBefore answering, use the brainstorming skill to plan your approach."

FEW_SHOT = (
    "\n\n"
    "## Using Skills\n"
    "You have access to skills via the Skill tool. Skills provide specialized "
    "methodologies and workflows. ALWAYS check available skills and use them "
    "when relevant — they significantly improve accuracy.\n\n"
    "### Example 1: Numeric / counting question\n"
    "User: How many volcanic eruptions in the 21st century have produced a "
    "plume height of at least 18 miles?\n"
    "Assistant thinking: This involves finding and counting items. "
    "Let me check for a numeric or quantitative skill.\n"
    "Assistant action: Skill({\"skill\": \"numeric-fact-answering\", "
    "\"args\": \"How many volcanic eruptions in the 21st century have produced a plume height of at least 18 miles?\"})\n"
    "Result: Skill provides an enumeration/verification methodology. "
    "The assistant systematically enumerates all candidates and cross-checks.\n\n"
    "### Example 2: Fact verification / historical question\n"
    "User: What Formula One car was driven in 1994 by the nephew of a racing "
    "driver from Italy who drove a Ferrari 312T?\n"
    "Assistant thinking: This requires verifying specific historical facts. "
    "Let me check for a fact-verification skill.\n"
    "Assistant action: Skill({\"skill\": \"historical_fact_verification\", "
    "\"args\": \"What Formula One car was driven in 1994 by the nephew of a racing driver from Italy who drove a Ferrari 312T?\"})\n"
    "Result: Skill provides a systematic fact-checking workflow. "
    "The assistant decomposes claims and verifies each one.\n\n"
    "### Example 3: General research question\n"
    "User: Which non-American agency has the most followers on X?\n"
    "Assistant thinking: This requires web research to find current data. "
    "Let me use brainstorming to plan my approach, then search.\n"
    "Assistant action: Skill({\"skill\": \"brainstorming\", "
    "\"args\": \"Which non-American agency has the most followers on X?\"})\n"
    "Result: Skill helps decompose the problem into search steps. "
    "The assistant then executes the research plan.\n\n"
    "### Example 4: Coding question\n"
    "User: [programming problem]\n"
    "Assistant thinking: This requires writing and testing code. "
    "Let me check for a code-testing or stdin-test skill.\n"
    "Assistant action: Skill({\"skill\": \"stdin-test-output\"})\n"
    "Result: Skill provides a test harness workflow. "
    "The assistant writes code, creates tests, and validates before submitting.\n\n"
    "Key pattern: ALWAYS check available skills and invoke the most relevant one "
    "BEFORE starting your work. Match the skill to the question type — "
    "numeric skills for counting/quantities, fact-verification for claims, "
    "brainstorming for research, testing skills for code.\n"
)

_ON = {"1", "true", "yes", "on", "nudge"}
_OFF = {"", "0", "false", "no", "off"}


def skill_nudge_mode() -> NudgeMode:
    raw = os.environ.get("EVOSKILL_SKILL_NUDGE", "").strip().lower()
    if raw in _OFF:
        return "off"
    if raw in _ON:
        return "nudge"
    if raw in {"fewshot", "few_shot", "few-shot", "2"}:
        return "fewshot"
    raise ValueError(
        f"EVOSKILL_SKILL_NUDGE={raw!r} is not one of 0/1/fewshot. "
        "Unset it for the default (no coaching)."
    )


def skill_nudge_text() -> str:
    """Coaching to append to the system prompt — '' when the flag is off."""
    mode = skill_nudge_mode()
    if mode == "off":
        return ""
    if mode == "nudge":
        return NUDGE
    return NUDGE + FEW_SHOT
