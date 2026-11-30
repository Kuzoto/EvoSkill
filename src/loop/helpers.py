"""Helper functions for the self-improving loop."""

from pathlib import Path
from typing import Any, TYPE_CHECKING

from src.harness.opencode.skill_utils import (
    ensure_skill_frontmatter,
    normalize_project_skill_frontmatter,
)
from src.harness.normalize import normalize_messages
from src.evaluation.trace_export import analyze_tools

if TYPE_CHECKING:
    from src.harness import AgentTrace
    from src.loop.outcomes import SampleOutcome
    from src.schemas import ProposerResponse, SkillProposerResponse, PromptProposerResponse

# Character budgets for the non-trace parts of the proposer query. Questions and
# answers are shown to give the failures context, not to be reproduced whole --
# a livecodebench problem statement runs to a few thousand characters and there
# are several failures per iteration.
_QUESTION_CHARS = 2_000
_SUCCESS_QUESTION_CHARS = 200
_SUCCESS_ANSWER_CHARS = 200


def _clip(text: str, limit: int) -> str:
    """Truncate to ``limit`` characters, noting how much was dropped."""
    text = str(text or "")
    if len(text) <= limit:
        return text
    return f"{text[:limit]}...[+{len(text) - limit} chars]"


def extract_tool_usage(trace: "AgentTrace") -> dict[str, Any]:
    """Extract tool/skill usage from an AgentTrace's messages payload.

    Harness-agnostic on purpose. opencode nests one session dump
    (``[{"messages": [{"parts": [...]}]}]``); Claude streams a flat list of SDK
    dataclasses. Assuming the opencode shape here crashed every Claude run at
    the first iteration with ``'SystemMessage' object has no attribute 'get'``,
    so normalise first and then walk for tool invocations generically.
    """
    tools_used: set[str] = set()
    skills_invoked: list[str] = []

    if not trace.messages:
        return {"tools_used": [], "skills_invoked": []}

    usage = analyze_tools(normalize_messages(trace.messages))
    for name, count in (usage.get("tool_counts") or {}).items():
        if name and name != "StructuredOutput":
            tools_used.add(name)
    for call in usage.get("skill_calls") or []:
        skill = call.get("skill")
        if skill:
            skills_invoked.append(skill)

    return {
        "tools_used": sorted(tools_used),
        "skills_invoked": skills_invoked,
    }


def _as_outcome(item: Any) -> "SampleOutcome":
    """Accept a SampleOutcome or the legacy 4-tuple shape.

    The loop passes SampleOutcome; the older
    ``(trace, agent_answer, ground_truth, category)`` tuple is still accepted so
    external callers and the existing tests keep working. A legacy tuple carries
    no question, score or reason, which is exactly the information the proposer
    was missing -- it degrades to the old, thinner query rather than failing.
    """
    from .outcomes import SampleOutcome

    if isinstance(item, SampleOutcome):
        return item
    trace, answer, ground_truth, category = item
    return SampleOutcome(
        trace=trace,
        question="",
        answer=answer,
        ground_truth=ground_truth,
        category=category,
        score=0.0,
    )


def build_proposer_query(
    traces_with_answers: list[Any],
    feedback_history: str,
    evolution_mode: str = "skill_only",
    truncation_level: int = 0,
    task_constraints: str = "",
    project_root: str | Path | None = None,
    skills_invoked: list[str] | None = None,
    tools_used: list[str] | None = None,
    successes: list[Any] | None = None,
    extra_protected: set[str] | None = None,
) -> str:
    """Build the query for the proposer agent from this iteration's samples.

    Args:
        traces_with_answers: The failing samples, as ``SampleOutcome`` objects
            (or legacy ``(trace, answer, ground_truth, category)`` tuples).
        feedback_history: Previous feedback history.
        evolution_mode: "skill_only" or "prompt_only" - affects trace truncation.
        truncation_level: Context reduction level (0=full, 1=moderate, 2=aggressive).
        task_constraints: Optional task-specific constraints to include in the query.
        extra_protected: Skills that are temporarily not valid edit targets,
            e.g. ones on an edit cooldown after repeated discarded rewrites.
            Listed separately from the permanent scaffolding so the reason the
            proposer cannot touch them is visible.
        successes: The samples that PASSED this iteration. Previously these were
            discarded, leaving the proposer with failures only: no way to tell
            which behaviours already work, and so no way to avoid proposing a
            skill that breaks them. They are summarised compactly -- the point
            is contrast, not another full transcript to read.

    Returns:
        Formatted query string for the proposer.
    """
    # Truncation level settings: (head_chars, tail_chars, feedback_lines, max_failures)
    TRUNCATION_SETTINGS = [
        (60_000, 60_000, None, None),    # Level 0: full
        (20_000, 10_000, 20, 3),         # Level 1: moderate
        (5_000, 2_000, 5, 2),            # Level 2: aggressive
    ]
    head_chars, tail_chars, feedback_lines, max_failures = TRUNCATION_SETTINGS[
        min(truncation_level, len(TRUNCATION_SETTINGS) - 1)
    ]

    failures = [_as_outcome(x) for x in traces_with_answers]
    wins = [_as_outcome(x) for x in (successes or [])]

    # Apply max_failures limit
    if max_failures is not None and len(failures) > max_failures:
        failures = failures[:max_failures]

    # Apply feedback truncation
    if feedback_lines is not None:
        feedback_lines_list = feedback_history.split("\n")
        if len(feedback_lines_list) > feedback_lines:
            feedback_history = "\n".join(feedback_lines_list[-feedback_lines:])

    # Get existing skills for context
    skills_dir = Path(project_root) / ".claude" / "skills" if project_root else Path(".claude/skills")
    existing_skills = []
    if skills_dir.exists():
        for skill_dir in skills_dir.iterdir():
            if skill_dir.is_dir() and (skill_dir / "SKILL.md").exists():
                existing_skills.append(skill_dir.name)

    # Scaffolding skills (brainstorming, skill-creator) stay visible as context
    # but are not legal edit targets -- otherwise every proposal collapses into
    # "edit brainstorming" and the run creates no new skills at all. See
    # src/loop/protected_skills.py.
    from .protected_skills import protected_skills

    protected = protected_skills()
    cooling = set(extra_protected or ())
    editable = [s for s in existing_skills if s not in protected and s not in cooling]
    scaffolding = [s for s in existing_skills if s in protected]
    on_cooldown = [s for s in existing_skills if s in cooling and s not in protected]
    skills_list = "\n".join([f"- {s}" for s in editable]) or "None"
    if scaffolding:
        skills_list += (
            "\n\nAlways-loaded scaffolding (the agent already has these; they are "
            "NOT valid edit targets -- do not propose action=\"edit\" against them, "
            "propose a new skill instead):\n"
            + "\n".join([f"- {s}" for s in scaffolding])
        )
    if on_cooldown:
        skills_list += (
            "\n\nActive but NOT editable right now -- rewrites of these have already "
            "been proposed and discarded repeatedly without improving the score, so "
            "further rewording is not the answer. They remain loaded for the agent; "
            "address a different gap, or encode the capability in a new skill:\n"
            + "\n".join([f"- {s}" for s in on_cooldown])
        )

    # Collect categories for summary
    categories = [o.category for o in failures]
    category_summary = ", ".join(sorted(set(categories)))

    # Build failure summaries with truncation-level-aware settings
    failure_sections = []
    for i, o in enumerate(failures, 1):
        # For prompt mode, use more aggressive truncation to focus on patterns
        # For skill mode, keep full trace to see tool usage (but respect truncation level)
        if evolution_mode == "prompt_only":
            # Prompt mode uses tighter truncation even at level 0
            effective_head = min(head_chars, 20_000)
            effective_tail = min(tail_chars, 10_000)
        else:
            effective_head = head_chars
            effective_tail = tail_chars

        trace_summary = o.trace.summarize(
            head_chars=effective_head, tail_chars=effective_tail
        )

        # The question was previously absent from this section AND from the
        # trace summary, so on a code benchmark the proposer saw a program and
        # a list of test cases but never the problem statement.
        question_block = (
            f"Question:\n{_clip(o.question, _QUESTION_CHARS)}\n\n" if o.question else ""
        )
        # "Why it failed" is the scorer's own account. Without it, a wrong edge
        # case, a crash and an unparseable answer are indistinguishable, and the
        # proposer fills the gap by inventing a theory about the harness.
        why_block = f"\nWhy it failed ({o.score_line()}):\n{o.detail}\n" if o.detail else ""

        failure_sections.append(f"""### Failure {i} [Category: {o.category}] [{o.score_line()}]
{question_block}{trace_summary}

Agent Answer: {o.answer}
Ground Truth: {o.ground_truth}
{why_block}""")

    failures_text = "\n".join(failure_sections)

    # Successes: compact by design. These exist to constrain the proposal, not
    # to be studied -- the proposer needs to know what already works so it does
    # not regress it, and a full transcript each would crowd out the failures.
    successes_section = ""
    if wins:
        win_lines = []
        for o in wins:
            q = _clip(o.question, _SUCCESS_QUESTION_CHARS) if o.question else "(question unavailable)"
            win_lines.append(
                f"- [{o.category}] {q}\n"
                f"    agent answered: {_clip(o.answer, _SUCCESS_ANSWER_CHARS)}  ({o.score_line()})"
            )
        skills_note = ""
        if skills_invoked:
            skills_note = (
                "\nSome of these may already be handled by an existing skill -- check the "
                "skill usage above before proposing something that duplicates it."
            )
        successes_section = f"""
## What Already Works ({len(wins)} sample(s) passed this iteration)

These are NOT problems to fix. They are the behaviour your proposal must not
break, and evidence of what the agent can already do unaided.{skills_note}

{chr(10).join(win_lines)}
"""

    constraints_section = f"\n## Task Constraints\n{task_constraints}\n" if task_constraints else ""

    # Build skill usage section from last eval
    skill_usage_section = ""
    if skills_invoked is not None:
        if skills_invoked:
            from collections import Counter
            counts = Counter(skills_invoked)
            invoked_str = ", ".join(f"{name} ({n}x)" for name, n in counts.most_common())
        else:
            invoked_str = "None"
        tools_str = ", ".join(tools_used) if tools_used else "None"
        skill_usage_section = f"""
## Skill Usage (from last evaluation)
Available skills: {', '.join(existing_skills) if existing_skills else 'None'}
Skills actually invoked during eval: {invoked_str}
Tools used: {tools_str}
NOTE: If an EDITABLE skill exists but is never invoked, the eval model does not find it useful -- consider editing it to be more discoverable or relevant. If the only skills being invoked are the always-loaded scaffolding, that is the signal that this run still lacks a real task skill: propose one with action="create".
"""

    # Only point the proposer at the successes section when there is one to read.
    regression_step = (
        '3. Check the gap against "What Already Works": a proposal that would change how\n'
        "   those passing samples are handled is a regression, not an improvement\n"
        if wins
        else "3. Prefer a proposal whose effect is confined to the failing pattern; a skill\n"
             "   that changes the agent's behaviour everywhere can regress what already works\n"
    )

    n_total = len(failures) + len(wins)
    tally = f"{len(failures)} of {n_total} sampled" if wins else f"{len(failures)} samples"

    return f"""## Existing Skills (check before proposing new ones)
{skills_list}
{skill_usage_section}{constraints_section}
## Previous Attempts Feedback
{feedback_history}
{successes_section}
## Current Failures ({tally}, across categories: {category_summary})

Analyze the patterns across these failures to identify a GENERAL improvement, not a fix for any single case.

{failures_text}

## Your Task
1. Identify what COMMON capability gap caused these failures
2. Ground that gap in the evidence above -- the rollout transcript and, where
   present, the scorer's "Why it failed". Do NOT theorise about how the
   evaluator or harness works and build a skill on that theory; a previous run
   asserted that markdown fences break the scorer, which was the opposite of
   the truth, and the resulting skill drove the score from 40% to 0%. If the
   evidence does not explain the failure, say so in your justification and
   propose for the part that IS explained.
{regression_step}4. If an EDITABLE skill above already covers that gap but failed to prevent it → propose EDITING it (action="edit", target_skill="skill-name")
5. Otherwise → propose a NEW skill (action="create"). A gap that only the always-loaded scaffolding touches counts as uncovered.
6. Reference any related DISCARDED iterations and explain how your proposal differs"""


def build_skill_query(proposer_trace: "AgentTrace[ProposerResponse]") -> str:
    """Build the query for the skill generator agent.

    Args:
        proposer_trace: The trace from the proposer agent.

    Returns:
        Formatted query string for the skill generator.
    """
    return f"""Proposed tool or skill (high level description): {proposer_trace.output.proposed_skill_or_prompt}

Justification: {proposer_trace.output.justification}"""


def build_prompt_query(
    proposer_trace: "AgentTrace[ProposerResponse]", original_prompt: str
) -> str:
    """Build the query for the prompt generator agent.

    Args:
        proposer_trace: The trace from the proposer agent.
        original_prompt: The original system prompt to optimize.

    Returns:
        Formatted query string for the prompt generator.
    """
    return f"""## Original Prompt
{original_prompt}

## Proposed Change
{proposer_trace.output.proposed_skill_or_prompt}

## Justification
{proposer_trace.output.justification}"""


def append_feedback(
    path: Path,
    iteration: str,
    proposal: str,
    justification: str,
    outcome: str | None = None,
    score: float | None = None,
    parent_score: float | None = None,
    active_skills: list[str] | None = None,
    skills_invoked: list[str] | None = None,
    tools_used: list[str] | None = None,
    failure_category: str | None = None,
    root_cause: str | None = None,
) -> None:
    """Append feedback entry to history file with outcome tracking.

    Args:
        path: Path to the feedback history file.
        iteration: Iteration identifier (e.g., "iter-1").
        proposal: The skill or prompt that was proposed.
        justification: Why this change was proposed.
        outcome: "improved", "no_improvement", or "discarded".
        score: The score achieved after applying this proposal.
        parent_score: The parent's score before this proposal.
        active_skills: List of skills that were active during evaluation.
        skills_invoked: Skills actually called via the skill tool during eval.
        tools_used: Tools used during eval (websearch, grep, etc.).
        failure_category: Category of failure (e.g., "methodology", "formatting").
        root_cause: Brief description of root cause.
    """
    # Build outcome section if available
    outcome_section = ""
    if outcome is not None:
        delta = (score - parent_score) if (score is not None and parent_score is not None) else None
        delta_str = f" ({delta:+.4f})" if delta is not None else ""
        score_str = f" (score: {score:.4f}{delta_str})" if score is not None else ""
        outcome_section = f"\n**Outcome**: {outcome.upper()}{score_str}"

    # Build diagnostic section
    diagnostic_section = ""
    if active_skills:
        diagnostic_section += f"\n**Active Skills**: {', '.join(active_skills)}"
    if skills_invoked is not None:
        if skills_invoked:
            from collections import Counter
            counts = Counter(skills_invoked)
            parts = [f"{name} ({n}x)" for name, n in counts.most_common()]
            diagnostic_section += f"\n**Skills Invoked**: {', '.join(parts)}"
        else:
            diagnostic_section += "\n**Skills Invoked**: None"
    if tools_used:
        diagnostic_section += f"\n**Tools Used**: {', '.join(tools_used)}"
    if failure_category:
        diagnostic_section += f"\n**Failure Category**: {failure_category}"
    if root_cause:
        diagnostic_section += f"\n**Root Cause**: {root_cause}"

    entry = f"""
## {iteration}
**Proposal**: {proposal}
**Justification**: {justification}{outcome_section}{diagnostic_section}

"""
    with open(path, "a") as f:
        f.write(entry)


def read_feedback_history(path: Path) -> str:
    """Read feedback history or return default message.

    Args:
        path: Path to the feedback history file.

    Returns:
        Contents of feedback file or default message.
    """
    if path.exists():
        return path.read_text()
    return "No previous attempts."


def update_prompt_file(file_path: Path, new_prompt: str) -> None:
    """Write the new prompt to prompt.txt.

    The Agent reads this file at runtime on each run().

    Args:
        file_path: Path to the prompt file.
        new_prompt: The new prompt content.
    """
    file_path.write_text(new_prompt.strip())


def build_skill_query_from_skill_proposer(
    proposer_trace: "AgentTrace[SkillProposerResponse]",
) -> str:
    """Build the query for the skill generator from a skill proposer trace.

    Args:
        proposer_trace: The trace from the skill proposer agent.

    Returns:
        Formatted query string for the skill generator.
    """
    return f"""Proposed tool or skill (high level description): {proposer_trace.output.proposed_skill}

Justification: {proposer_trace.output.justification}"""


def build_prompt_query_from_prompt_proposer(
    proposer_trace: "AgentTrace[PromptProposerResponse]",
    original_prompt: str,
) -> str:
    """Build the query for the prompt generator from a prompt proposer trace.

    Args:
        proposer_trace: The trace from the prompt proposer agent.
        original_prompt: The original system prompt to optimize.

    Returns:
        Formatted query string for the prompt generator.
    """
    return f"""## Original Prompt
{original_prompt}

## Proposed Change
{proposer_trace.output.proposed_prompt_change}

## Justification
{proposer_trace.output.justification}"""
