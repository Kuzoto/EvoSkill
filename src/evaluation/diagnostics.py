"""Scored outcomes that carry a reason, for the skill proposer.

Why this exists
---------------
A scorer's signature is ``(question, predicted, ground_truth) -> float``. That
float is the whole contract, so everything a scorer learns while deciding is
thrown away at the return statement. On livecodebench the scorer executes the
program against every test case and therefore knows exactly which test failed,
what the program printed, and what traceback it raised -- and discards all of
it. The loop then handed the proposer a bare ``[FAIL]`` and asked it to infer
the defect from source code alone.

``Diagnosis`` lets a scorer return the reason alongside the number, so the loop
can show the proposer *why* a sample failed instead of only *that* it failed. A
benchmark with nothing useful to add simply has no diagnoser, and the loop falls
back to the plain float.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Diagnosis:
    """A score plus a human-readable account of how it was reached.

    Attributes:
        score: What the plain scorer would have returned. A diagnoser must
            agree with its scorer here -- the loop uses this for the pass/fail
            decision, so a disagreement would make training-sample labels and
            program scores diverge, which is the exact bug this module exists
            to help clean up.
        detail: Why, in prose the proposer can act on. Empty when there is
            nothing to add beyond the score.
        partial: Fractional credit (e.g. 7 of 10 tests) when the metric is
            all-or-nothing but the underlying signal is graded. ``None`` when
            the notion does not apply. This never feeds selection -- it exists
            so the proposer can tell "nearly right" from "crashed on import".
    """

    score: float
    detail: str = ""
    partial: float | None = None
    meta: dict = field(default_factory=dict)

    def summary(self) -> str:
        """One-line header describing the outcome."""
        bits = [f"score={self.score:.2f}"]
        if self.partial is not None and self.partial != self.score:
            bits.append(f"partial_credit={self.partial:.2f}")
        return ", ".join(bits)
