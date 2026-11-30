"""Render an agent rollout as a readable transcript for the skill proposer.

Why this exists
---------------
``AgentTrace.summarize()`` used to show the proposer only ``trace.result`` --
for the Claude harness that is ``ResultMessage.result``, i.e. the final
assistant message and nothing else. The agent's tool calls, the commands it
ran, the stderr it saw and the tests it tried were all dropped, even though
``AgentTrace.messages`` carried the whole transcript the entire time. The
docstring in ``build_proposer_query`` said "keep full trace to see tool usage"
and budgeted 60,000+60,000 characters of truncation for it; in practice it was
truncating a few hundred characters of final text.

The cost of that gap was not abstract. With no execution evidence, the proposer
had to invent a mechanism for every failure it was shown, and on livecodebench
it did exactly that -- ``iter-skill-1`` of the ``sonnet46_lcb_dpo_v4`` run
confidently asserted "Do NOT wrap your code in ```python markers ... Backticks
cause a SyntaxError and the code will never execute", which was precisely
backwards (the extractor *required* the fence). The agent obeyed the new skill,
the extractor returned ``None``, and four iterations scored 0-5%.

A transcript is the cheapest available antidote: it shows what the agent
actually did instead of asking the proposer to guess.
"""

from __future__ import annotations

import json
from typing import Any

from .normalize import _walk, normalize_messages

# Tool-ish node types across harnesses. Claude emits "tool_use"; opencode uses
# "tool"/"toolInvocation"; OpenAI-style payloads use "function_call".
_TOOL_TYPES = {
    "tool",
    "tool_use",
    "tool_call",
    "tool-call",
    "function_call",
    "toolInvocation",
}
_NAME_KEYS = ("name", "tool", "toolName", "tool_name", "function")
_ARG_KEYS = ("input", "args", "arguments", "parameters", "state")

# Arguments worth showing. A tool call's full input can be an entire file, so the
# renderer shows the fields that identify *what* was done and truncates values.
_ARG_VALUE_CHARS = 400


def _node_type(d: dict) -> str:
    t = d.get("type")
    return t.strip() if isinstance(t, str) else ""


def _is_tool_node(d: dict) -> bool:
    return _node_type(d) in _TOOL_TYPES or "toolInvocations" in d


def _tool_name(d: dict) -> str | None:
    for k in _NAME_KEYS:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
        if isinstance(v, dict):
            n = v.get("name")
            if isinstance(n, str) and n.strip():
                return n.strip()
    return None


def _tool_args(d: dict) -> dict[str, Any]:
    """Best-effort extraction of a tool call's arguments as a dict."""
    fn = d.get("function")
    if isinstance(fn, dict):
        nested = _tool_args(fn)
        if nested:
            return nested
    for key in _ARG_KEYS:
        v = d.get(key)
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except Exception:
                # A bare string argument is still worth showing.
                return {key: v}
        if isinstance(v, dict) and v:
            return v
    return {}


def _fmt_args(args: dict[str, Any]) -> str:
    if not args:
        return ""
    parts = []
    for k, v in args.items():
        s = v if isinstance(v, str) else json.dumps(v, default=str)
        s = s.replace("\n", "\\n")
        if len(s) > _ARG_VALUE_CHARS:
            s = f"{s[:_ARG_VALUE_CHARS]}...[+{len(s) - _ARG_VALUE_CHARS} chars]"
        parts.append(f"{k}={s}")
    return " ".join(parts)


def _tool_result(d: dict, max_output: int) -> tuple[str, str]:
    """Return (status, output) for a tool call, as attached by normalize_messages."""
    r = d.get("result")
    if not isinstance(r, dict):
        # opencode nests status under "state".
        st = d.get("state")
        r = st if isinstance(st, dict) else {}
    status = r.get("status")
    status = status.strip() if isinstance(status, str) else ("error" if r.get("is_error") else "")
    out = r.get("output")
    if not isinstance(out, str):
        out = "" if out is None else str(out)
    out = out.strip()
    if len(out) > max_output:
        out = f"{out[:max_output]}\n...[+{len(out) - max_output} chars of output omitted]"
    return status, out


def _tool_result_texts(nodes: Any) -> set[int]:
    """Hashes of text blocks that belong to a tool_result, not to the assistant.

    Claude delivers a tool result as a ``tool_result`` block whose ``content``
    is itself a list of ``{"type": "text"}`` blocks. A blind walk therefore
    reaches that text twice -- once as the tool's output (capped) and once as
    free-standing assistant text (uncapped) -- which both duplicated the
    evidence and let a single large tool result blow past every budget here.
    """
    seen: set[int] = set()
    for d in _walk(nodes):
        if _node_type(d) != "tool_result":
            continue
        for inner in _walk(d.get("content")):
            t = inner.get("text")
            if isinstance(t, str) and t:
                seen.add(hash(t))
    return seen


def render_transcript(
    messages: Any,
    *,
    max_tool_output: int = 2_000,
    max_text: int = 4_000,
    max_steps: int = 80,
    normalize: bool = True,
) -> str:
    """Render a rollout's messages as an ordered, readable transcript.

    Args:
        messages: Raw or normalized ``AgentTrace.messages``.
        max_tool_output: Characters of each tool result to keep. Tool output is
            where the useful evidence lives (a traceback, a failing assertion),
            but also where a transcript blows up, so it is capped per call
            rather than globally.
        max_text: Characters of each assistant text block to keep.
        max_steps: Stop after this many rendered steps.
        normalize: Run ``normalize_messages`` first. Pass False when the caller
            already normalized, to avoid walking the structure twice.

    Returns:
        The transcript, or "" when there is nothing renderable. Returning ""
        rather than raising matters: a malformed or empty ``messages`` payload
        must degrade to the old behaviour, never kill an iteration.
    """
    if not messages:
        return ""
    try:
        nodes = normalize_messages(messages) if normalize else messages
    except Exception:
        return ""

    lines: list[str] = []
    steps = 0
    try:
        seen_text: set[int] = _tool_result_texts(nodes)
    except Exception:
        seen_text = set()

    try:
        for d in _walk(nodes):
            if steps >= max_steps:
                lines.append(f"[... transcript truncated at {max_steps} steps ...]")
                break

            if _is_tool_node(d):
                name = _tool_name(d) or "tool"
                if name == "StructuredOutput":
                    # Harness plumbing for the JSON answer, not agent behaviour.
                    continue
                args = _fmt_args(_tool_args(d))
                status, out = _tool_result(d, max_tool_output)
                header = f"[tool] {name}"
                if args:
                    header += f"({args})"
                if status:
                    header += f" -> {status}"
                lines.append(header)
                if out:
                    label = "stderr/output" if status == "error" else "output"
                    lines.append(f"  {label}: {out}")
                steps += 1
                continue

            if _node_type(d) == "text":
                t = d.get("text")
                if not isinstance(t, str) or not t.strip():
                    continue
                # The same text block can be reached by more than one path
                # through a nested payload; dedupe by identity of the content.
                key = hash(t)
                if key in seen_text:
                    continue
                seen_text.add(key)
                body = t.strip()
                if len(body) > max_text:
                    body = f"{body[:max_text]}\n...[+{len(body) - max_text} chars of text omitted]"
                lines.append(f"[text] {body}")
                steps += 1
    except Exception:
        # Partial transcript beats none.
        pass

    return "\n".join(lines)
