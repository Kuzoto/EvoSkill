"""Skills the skill proposer may not pick as an ``action="edit"`` target.

Why this exists
---------------
``brainstorming`` and ``skill-creator`` are *scaffolding*: they ship with every
run's ``.claude/skills`` and exist to shape how the agent thinks, not to encode
task knowledge. Three things in the proposer's context conspire to make them
the only thing it ever edits:

* ``brainstorming``'s own description claims it applies "before answering any
  task", so the anti-pattern rule "DON'T propose a new skill if an existing one
  covers similar ground -> propose an EDIT instead" matches it every time.
* The proposer prompt used to *mandate* reading
  ``.claude/skills/brainstorming/SKILL.md`` before proposing, so that file was
  the most salient text in its context on every iteration.
* Editing prose in an always-loaded skill is a smaller, safer-looking step than
  designing a new capability, so it wins on the proposer's own YAGNI rule.

Observed effect: ``frames-full`` (job 6409) proposed ``edit:brainstorming`` on
5 of 5 iterations and created zero new skills in 630 rollouts; ``livecodebench``
(job 6410) created 3 real skills in iterations 1-3, then switched to
``edit:brainstorming`` for iterations 4-8, and its winning program carries no
new skill at all. That yields nothing to contrast with-skills against
without-skills, which is the whole point of these runs.

Protecting a skill does **not** hide it. The agent still loads it at inference
time and the proposer still sees it listed as available context; it just stops
being a legal mutation target, so a capability gap has to become a new skill.

Override with ``EVOSKILL_PROPOSER_PROTECT`` (comma-separated). Set it to the
empty string to protect nothing and restore the old behaviour.

Edit cooldown
-------------
Protecting the scaffolding fixes where the proposer edits, not how long it keeps
editing. Once a run creates a real task skill, that skill becomes the new edit
magnet: in livecodebench job 7005, iteration 3 created ``stdin-input-rule``
(+10%, the run's only genuine win) and then iterations 7, 8, 9, 10 and 11 were
ALL ``edit:stdin-input-rule``. Iteration 7's edit tied the best score; 8, 9 and
10 were discarded at 40%, 40% and 45% against a 50% parent, and 11 was still
rewriting the same "Submission format" section when the job hit its wall. Five
of ten iterations went on rewording one file.

``EditCooldown`` puts a bound on that: after a skill's edits have been discarded
``EVOSKILL_EDIT_COOLDOWN`` times in a row (default 2), it stops being an edit
target until something about it changes. One failed refinement is information;
three in a row is a loop. A successful edit resets the count, so a skill that
is genuinely still improving is never blocked.
"""

import os

_DEFAULT_PROTECT = ("brainstorming", "skill-creator")
_DEFAULT_COOLDOWN = 2


def protected_skills() -> set[str]:
    """Names the proposer must not target with ``action="edit"``."""
    raw = os.environ.get("EVOSKILL_PROPOSER_PROTECT")
    if raw is None:
        return set(_DEFAULT_PROTECT)
    return {x.strip() for x in raw.split(",") if x.strip()}


def is_protected(skill: str | None, extra: set[str] | None = None) -> bool:
    """True if ``skill`` may not be edited.

    Args:
        skill: Candidate edit target.
        extra: Additional names to treat as protected for this decision, e.g.
            an ``EditCooldown``'s current blocklist.
    """
    if not skill:
        return False
    name = skill.strip()
    if extra and name in extra:
        return True
    return name in protected_skills()


def cooldown_threshold() -> int:
    """Consecutive discarded edits after which a skill stops being editable.

    0 or a negative value disables the cooldown.
    """
    raw = os.environ.get("EVOSKILL_EDIT_COOLDOWN", "").strip()
    if not raw:
        return _DEFAULT_COOLDOWN
    try:
        return int(raw)
    except ValueError:
        return _DEFAULT_COOLDOWN


class EditCooldown:
    """Tracks consecutive discarded edits per skill.

    Deliberately not persisted across runs: a ``--continue`` starts with every
    skill editable again, because the cooldown is about breaking a spiral inside
    one run, not a permanent judgement on the skill.
    """

    def __init__(self, threshold: int | None = None):
        self.threshold = cooldown_threshold() if threshold is None else threshold
        self._discards: dict[str, int] = {}

    def record(self, skill: str | None, improved: bool) -> None:
        """Record the outcome of an edit to ``skill``.

        Args:
            skill: The edited skill, or None if the iteration created one.
            improved: True if the resulting program was kept on the frontier.
        """
        if not skill:
            return
        name = skill.strip()
        if improved:
            self._discards.pop(name, None)
        else:
            self._discards[name] = self._discards.get(name, 0) + 1

    def blocked(self) -> set[str]:
        """Skills currently over the threshold."""
        if self.threshold <= 0:
            return set()
        return {s for s, n in self._discards.items() if n >= self.threshold}

    def describe(self, skill: str) -> str:
        n = self._discards.get(skill.strip(), 0)
        return f"{n} consecutive discarded edit(s), threshold {self.threshold}"
