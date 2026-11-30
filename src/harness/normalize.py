"""Harness-agnostic message normalisation.

opencode and codex stream plain JSON (nested dicts); the Claude Agent SDK
streams *dataclass instances* — ``SystemMessage``, ``AssistantMessage``,
``ToolUseBlock``, ``ToolResultBlock`` … Everything downstream of a run walks
dicts: ``trace_export.analyze_tools``, ``loop.helpers.extract_tool_usage`` and
the SkillFT SDPO/DPO collectors. Handed SDK objects they see nothing, so a
``HARNESS=claude`` run reported zero tool and zero Skill calls, and
``json.dumps(..., default=str)`` froze every message into its ``repr`` string,
leaving the saved traces unparseable.

Converting once, here, keeps that knowledge in a single place:
  * dataclass / pydantic objects become dicts;
  * each gets the ``type`` discriminator the SDK encodes in its class name
    (``ToolUseBlock`` -> ``tool_use``), since the dataclasses carry no such
    field and the generic detectors key off it;
  * a tool's outcome, which Claude reports in a *later* ``ToolResultBlock``,
    is copied onto the originating ``tool_use`` so status readers that expect
    opencode's self-contained shape still find it.

Dicts from the other harnesses pass through untouched.
"""
from __future__ import annotations

import dataclasses
import re
from typing import Any

_MAX_DEPTH = 40

# SDK class name -> the "type" discriminator used across the codebase. Anything
# unlisted falls back to a snake_case of the class name with Block/Message cut.
_TYPE_BY_CLASS = {
    "TextBlock": "text",
    "ThinkingBlock": "thinking",
    "ToolUseBlock": "tool_use",
    "ToolResultBlock": "tool_result",
    "SystemMessage": "system",
    "AssistantMessage": "assistant",
    "UserMessage": "user",
    "ResultMessage": "result",
}


def _fallback_type(cls_name: str) -> str:
    base = re.sub(r"(Block|Message)$", "", cls_name) or cls_name
    return re.sub(r"(?<!^)(?=[A-Z])", "_", base).lower()


def normalize(node: Any, depth: int = 0) -> Any:
    """Recursively turn SDK objects into plain JSON-able dicts/lists."""
    if depth > _MAX_DEPTH:
        return node
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        out = {
            f.name: normalize(getattr(node, f.name, None), depth + 1)
            for f in dataclasses.fields(node)
        }
        cls = type(node).__name__
        out.setdefault("type", _TYPE_BY_CLASS.get(cls, _fallback_type(cls)))
        out.setdefault("_class", cls)
        return out
    dump = getattr(node, "model_dump", None)  # pydantic v2
    if callable(dump) and not isinstance(node, type):
        try:
            return normalize(dump(), depth + 1)
        except Exception:
            pass
    if isinstance(node, dict):
        return {k: normalize(v, depth + 1) for k, v in node.items()}
    if isinstance(node, (list, tuple)):
        return [normalize(v, depth + 1) for v in node]
    return node


def _walk(node: Any, depth: int = 0):
    if depth > _MAX_DEPTH:
        return
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v, depth + 1)
    elif isinstance(node, (list, tuple)):
        for v in node:
            yield from _walk(v, depth + 1)


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict):
                parts.append(str(c.get("text") or c.get("content") or ""))
            else:
                parts.append(str(c))
        return "\n".join(p for p in parts if p)
    return "" if content is None else str(content)


def attach_tool_results(messages: Any) -> Any:
    """Copy each ToolResultBlock onto the tool_use it answers (in place).

    opencode nests a tool's status inside the call itself; Claude emits it as a
    separate block in the *next* message. Without this bridge every Skill call
    in a Claude trace looks statusless, so a call for a skill that does not
    exist is indistinguishable from one that returned content.
    """
    results: dict[str, dict] = {}
    for d in _walk(messages):
        if d.get("type") == "tool_result":
            tid = d.get("tool_use_id")
            if isinstance(tid, str) and tid:
                results[tid] = d
    if not results:
        return messages
    for d in _walk(messages):
        if d.get("type") == "tool_use" and isinstance(d.get("id"), str):
            r = results.get(d["id"])
            if r is None or "result" in d:
                continue
            d["result"] = {
                "status": "error" if r.get("is_error") else "completed",
                "output": _result_text(r.get("content"))[:4000],
                "is_error": bool(r.get("is_error")),
            }
    return messages


def normalize_messages(messages: Any) -> Any:
    """normalize() + attach_tool_results(); the entry point callers want."""
    if messages is None:
        return None
    return attach_tool_results(normalize(messages))
