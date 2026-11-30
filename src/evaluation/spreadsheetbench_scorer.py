"""Grade a reported SpreadsheetBench answer grid against the golden cell values.

The dataset built by SkillFT's `build_spreadsheetbench_dataset.py` stores `ground_truth` as
the golden workbook's values at the task's answer range, tab-separated in reading order, and
asks the agent to report the same. Comparison uses SpreadsheetBench's own value semantics,
ported from the official `evaluation/evaluation.py` (and matching SkillOpt's port):

  * numbers, and strings that parse as numbers, are compared after ``round(float(v), 2)``
    — a fixed 2-decimal quantization, NOT a tolerance;
  * ``datetime.time`` is stringified with microseconds stripped;
  * ``datetime.datetime`` becomes an Excel serial day rounded to a whole day;
  * ``""`` and ``None`` are equal; otherwise differing types fail.

Formatting is deliberately not compared, as in the official evaluator.

What this does *not* check is whether the agent could write a correct workbook — EvoSkill has
no per-question working directory, so the adaptation grades reported values instead. Scores
are not comparable to the SpreadsheetBench leaderboard.
"""
from __future__ import annotations

import datetime
import re

_FENCE = re.compile(r"```[a-zA-Z]*\n?|```")
_SPLIT = re.compile(r"\t+| \| |\s{2,}")


def _datetime_to_float(dt: datetime.datetime) -> float:
    return (dt - datetime.datetime(1899, 12, 30)).days + \
        (dt - datetime.datetime(1899, 12, 30)).seconds / 86400.0


def _transform(v):
    if isinstance(v, bool):
        return round(float(v), 2)
    if isinstance(v, (int, float)):
        return round(float(v), 2)
    if isinstance(v, datetime.time):
        return str(v)[:-3]
    if isinstance(v, datetime.datetime):
        return round(_datetime_to_float(v), 0)
    if isinstance(v, str):
        s = v.strip()
        # A reported number may carry presentation the workbook value does not: thousands
        # separators, a currency mark, a trailing percent, parenthesised negatives.
        cleaned = s.replace(",", "").replace("$", "").replace(" ", "").strip()
        if cleaned.startswith("(") and cleaned.endswith(")"):
            cleaned = "-" + cleaned[1:-1]
        try:
            return round(float(cleaned), 2)
        except ValueError:
            return s
    return v


def _equal(a, b) -> bool:
    a, b = _transform(a), _transform(b)
    if (a == "" and b is None) or (a is None and b == ""):
        return True
    if (a == "" and b == "") or (a is None and b is None):
        return True
    if type(a) is not type(b):
        return False
    return a == b


def _cells(text: str) -> list[str]:
    """Flatten reported text into cells, in reading order."""
    body = _FENCE.sub("", str(text or ""))
    out: list[str] = []
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        # a markdown separator row (|---|---|) carries no values
        if set(line) <= set("|-: "):
            continue
        line = line.strip("|").strip()
        out.extend(part.strip() for part in _SPLIT.split(line))
    return out


def score_spreadsheetbench(question: str, predicted: str, ground_truth: str) -> float:
    """1.0 only if every expected cell matches, in order; else 0.0."""
    gold = _cells(ground_truth)
    pred = _cells(predicted)
    if not gold:
        return 0.0
    if len(pred) != len(gold):
        # A model that adds a header row or a trailing total reports more cells than asked.
        # Accept a run of the right length only when it is unambiguous: the tail, which is
        # where the values land after a preamble.
        if len(pred) > len(gold):
            pred = pred[-len(gold):]
        else:
            return 0.0
    return 1.0 if all(_equal(g, p) for g, p in zip(gold, pred)) else 0.0
