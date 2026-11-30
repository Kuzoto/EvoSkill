"""What the loop learned about one training sample, as one record.

The loop used to pass the proposer a bare 4-tuple
``(trace, agent_answer, ground_truth, category)``, and only for samples that
failed. Three things the proposer needed were therefore structurally absent:

* **The question.** ``AgentTrace`` has no question field and the query template
  had no slot for one, so on livecodebench the proposer was shown a program and
  a JSON blob of test cases but never the problem the program was meant to
  solve.
* **The score.** Only the pass/fail verdict survived, so "passed 7 of 10 tests"
  and "crashed on import" arrived looking identical.
* **The successes.** Only failures were passed on, so the proposer had no
  counterexamples and could not tell which behaviours the agent already got
  right -- every proposal was written blind to what it might break.

``SampleOutcome`` carries all of it for passes and failures alike.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from src.harness import AgentTrace

# The loop's definition of "correct". Scores are graded in principle but every
# selection decision in EvoSkill is a threshold on this value.
PASS_THRESHOLD = 0.8


@dataclass
class SampleOutcome:
    """One training sample, run and judged.

    Attributes:
        trace: The rollout. ``trace.summarize()`` renders it for the proposer.
        question: The problem as given to the agent.
        answer: What the agent answered.
        ground_truth: The expected answer.
        category: The dataset category the sample was drawn from.
        score: The scorer's value, graded, not thresholded.
        detail: Why it scored that way, when the scorer could say. Empty
            otherwise.
        partial: Fractional credit when the metric is all-or-nothing but the
            underlying signal is graded (e.g. tests passed). ``None`` when the
            notion does not apply.
    """

    trace: "AgentTrace"
    question: str
    answer: str
    ground_truth: str
    category: str
    score: float
    detail: str = ""
    partial: float | None = None

    @property
    def passed(self) -> bool:
        return self.score >= PASS_THRESHOLD

    def score_line(self) -> str:
        """Compact score description for the proposer query."""
        bits = [f"score {self.score:.2f}"]
        if self.partial is not None and abs(self.partial - self.score) > 1e-9:
            bits.append(f"partial credit {self.partial:.0%}")
        return ", ".join(bits)


def split_outcomes(
    outcomes: list[SampleOutcome],
) -> tuple[list[SampleOutcome], list[SampleOutcome]]:
    """Split into (failures, successes), preserving order."""
    failures = [o for o in outcomes if not o.passed]
    successes = [o for o in outcomes if o.passed]
    return failures, successes


def score_sample(
    scorer: Any,
    diagnoser: Any,
    question: str,
    answer: str,
    ground_truth: str,
) -> tuple[float, str, float | None]:
    """Score one sample, using the diagnoser when the benchmark has one.

    Returns ``(score, detail, partial)``.

    Note what is NOT done here: the answer and ground truth are passed through
    verbatim. The loop previously scored training samples as
    ``scorer(q, answer.strip().lower(), gt.strip().lower())`` while programs
    were scored without that normalisation, so the training labels and the
    optimised metric disagreed. Lowercasing both sides is harmless for a scorer
    that compares strings -- multi_tolerance lowercases internally anyway -- but
    livecodebench *executes* the prediction, and Python is case-sensitive.
    Measured on six livecodebench solutions that score 1.00 unmodified, two
    scored 0.00 once lowercased (``True``, ``None``, imports and class names all
    break), so roughly a third of correct training solutions were reported to
    the proposer as failures with no reason given. Training samples are now
    judged exactly as programs are.
    """
    if diagnoser is not None:
        try:
            d = diagnoser(question, answer, ground_truth)
            return float(d.score), str(d.detail or ""), d.partial
        except Exception as exc:
            # A broken diagnoser must not cost us the iteration; fall through to
            # the plain scorer and say so, so the loss of detail is visible.
            detail = f"[diagnoser raised {type(exc).__name__}: {exc}]"
            return float(scorer(question, answer, ground_truth)), detail, None
    return float(scorer(question, answer, ground_truth)), "", None
