"""Tests for the feedback the skill proposer receives.

These cover the loop's information path: what a training sample's outcome
records, how a rollout is rendered, what a scorer is allowed to explain, and
what ends up in the proposer's query. Each test here corresponds to something
the proposer could not previously see.
"""

import pytest

from src.harness.agent import AgentTrace
from src.harness.transcript import render_transcript
from src.loop.outcomes import SampleOutcome, score_sample, split_outcomes


def _trace(result_text="final answer", messages=None, parse_error=None):
    return AgentTrace(
        duration_ms=1000,
        total_cost_usd=0.01,
        num_turns=3,
        usage={},
        result=result_text,
        is_error=False,
        messages=messages or [],
        model="claude-sonnet-4-6",
        parse_error=parse_error,
    )


# Claude streams a flat list of messages whose content is a list of blocks, with
# tool results arriving in a LATER message keyed by tool_use_id.
CLAUDE_MESSAGES = [
    {"type": "user", "content": [{"type": "text", "text": "Solve the problem."}]},
    {
        "type": "assistant",
        "content": [
            {"type": "text", "text": "I will test my solution first."},
            {
                "type": "tool_use",
                "id": "tu_1",
                "name": "Bash",
                "input": {"command": "python3 sol.py < in.txt"},
            },
        ],
    },
    {
        "type": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "tu_1",
                "is_error": True,
                "content": [{"type": "text", "text": "Traceback: NameError: name 'true' is not defined"}],
            }
        ],
    },
]

# opencode nests one session dump and carries status inside the call itself.
OPENCODE_MESSAGES = [
    {
        "messages": [
            {
                "parts": [
                    {"type": "text", "text": "Checking the sample case."},
                    {
                        "type": "tool",
                        "tool": "bash",
                        "state": {
                            "input": {"command": "pytest -q"},
                            "status": "completed",
                            "output": "1 passed",
                        },
                    },
                ]
            }
        ]
    }
]


class TestRenderTranscript:
    def test_renders_claude_tool_call_with_name_and_args(self):
        out = render_transcript(CLAUDE_MESSAGES)
        assert "[tool] Bash" in out
        assert "python3 sol.py" in out

    def test_surfaces_stderr_from_a_failed_tool_call(self):
        # This is the whole point: the proposer must be able to see the error
        # the agent saw, instead of inferring a cause from the final answer.
        out = render_transcript(CLAUDE_MESSAGES)
        assert "NameError" in out
        assert "error" in out

    def test_renders_assistant_text(self):
        out = render_transcript(CLAUDE_MESSAGES)
        assert "I will test my solution first." in out

    def test_handles_opencode_nested_shape(self):
        out = render_transcript(OPENCODE_MESSAGES)
        assert "[tool] bash" in out
        assert "pytest -q" in out
        assert "1 passed" in out

    def test_empty_messages_give_empty_string(self):
        assert render_transcript([]) == ""
        assert render_transcript(None) == ""

    def test_malformed_messages_do_not_raise(self):
        # Degrading to a partial or empty transcript is required: an odd message
        # shape must not kill the iteration that was about to propose a skill.
        for junk in ("a string", 42, [{"type": "tool_use"}], [[[{}]]]):
            assert isinstance(render_transcript(junk), str)

    def test_caps_tool_output(self):
        msgs = [
            {
                "type": "assistant",
                "content": [
                    {"type": "tool_use", "id": "t", "name": "Bash", "input": {}},
                ],
            },
            {
                "type": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t",
                        "content": [{"type": "text", "text": "x" * 5000}],
                    }
                ],
            },
        ]
        out = render_transcript(msgs, max_tool_output=100)
        assert "chars of output omitted" in out
        assert len(out) < 2000

    def test_skips_structured_output_plumbing(self):
        msgs = [
            {
                "type": "assistant",
                "content": [
                    {"type": "tool_use", "id": "s", "name": "StructuredOutput", "input": {}}
                ],
            }
        ]
        assert "StructuredOutput" not in render_transcript(msgs)


class TestSummarizeIncludesTranscript:
    def test_transcript_section_present_when_messages_exist(self):
        s = _trace(messages=CLAUDE_MESSAGES).summarize()
        assert "Rollout Transcript" in s
        assert "NameError" in s

    def test_no_transcript_section_without_messages(self):
        s = _trace(messages=[]).summarize()
        assert "Rollout Transcript" not in s
        assert "Final Response" in s

    def test_transcript_can_be_disabled(self):
        s = _trace(messages=CLAUDE_MESSAGES).summarize(include_transcript=False)
        assert "Rollout Transcript" not in s

    def test_long_transcript_is_elided_not_dropped(self):
        msgs = [
            {
                "type": "assistant",
                "content": [{"type": "text", "text": "A" * 400}, {"type": "text", "text": "B" * 400}],
            }
        ]
        s = _trace(messages=msgs).summarize(head_chars=100, tail_chars=100)
        assert "characters elided" in s


class TestScoreSample:
    def test_does_not_lowercase_the_prediction(self):
        """The loop used to lowercase both sides before scoring train samples.

        Program scoring never did, so training labels disagreed with the metric
        being optimised. For livecodebench, where the prediction is executed,
        that turned correct solutions into reported failures.
        """
        seen = {}

        def scorer(question, predicted, ground_truth):
            seen["predicted"] = predicted
            seen["ground_truth"] = ground_truth
            return 1.0

        score_sample(scorer, None, "q", "True if N else None", "Expected VALUE")
        assert seen["predicted"] == "True if N else None"
        assert seen["ground_truth"] == "Expected VALUE"

    def test_uses_diagnoser_when_present(self):
        from src.evaluation.diagnostics import Diagnosis

        def scorer(q, p, g):
            raise AssertionError("scorer must not be called when a diagnoser exists")

        def diagnoser(q, p, g):
            return Diagnosis(score=0.0, detail="test 2 failed: expected 7, got 8", partial=0.5)

        score, detail, partial = score_sample(scorer, diagnoser, "q", "a", "gt")
        assert score == 0.0
        assert "expected 7, got 8" in detail
        assert partial == 0.5

    def test_falls_back_when_diagnoser_raises(self):
        def scorer(q, p, g):
            return 0.25

        def diagnoser(q, p, g):
            raise RuntimeError("sandbox exploded")

        score, detail, partial = score_sample(scorer, diagnoser, "q", "a", "gt")
        assert score == 0.25
        assert "sandbox exploded" in detail
        assert partial is None


class TestSampleOutcome:
    def test_pass_threshold(self):
        base = dict(trace=_trace(), question="q", answer="a", ground_truth="g", category="c")
        assert SampleOutcome(score=0.8, **base).passed
        assert SampleOutcome(score=1.0, **base).passed
        assert not SampleOutcome(score=0.79, **base).passed

    def test_split_preserves_order(self):
        base = dict(trace=_trace(), question="q", answer="a", ground_truth="g", category="c")
        outs = [
            SampleOutcome(score=1.0, **base),
            SampleOutcome(score=0.0, **base),
            SampleOutcome(score=0.9, **base),
            SampleOutcome(score=0.1, **base),
        ]
        failures, successes = split_outcomes(outs)
        assert [o.score for o in failures] == [0.0, 0.1]
        assert [o.score for o in successes] == [1.0, 0.9]

    def test_score_line_reports_partial_credit(self):
        base = dict(trace=_trace(), question="q", answer="a", ground_truth="g", category="c")
        assert "partial credit 70%" in SampleOutcome(score=0.0, partial=0.7, **base).score_line()
        assert "partial" not in SampleOutcome(score=1.0, partial=1.0, **base).score_line()


class TestProposerQueryContents:
    def _outcome(self, **kw):
        base = dict(
            trace=_trace(messages=CLAUDE_MESSAGES),
            question="Compute the sum of N terms.",
            answer="print(0)",
            ground_truth='[{"input": "1", "output": "2024"}]',
            category="easy",
            score=0.0,
        )
        base.update(kw)
        return SampleOutcome(**base)

    def test_includes_the_question(self, tmp_path):
        from src.loop.helpers import build_proposer_query

        q = build_proposer_query([self._outcome()], "", project_root=tmp_path)
        assert "Compute the sum of N terms." in q

    def test_includes_the_score(self, tmp_path):
        from src.loop.helpers import build_proposer_query

        q = build_proposer_query([self._outcome(score=0.0, partial=0.7)], "", project_root=tmp_path)
        assert "partial credit 70%" in q

    def test_includes_the_scorer_reason(self, tmp_path):
        from src.loop.helpers import build_proposer_query

        q = build_proposer_query(
            [self._outcome(detail="test 2: expected 2024, actual 2025")],
            "",
            project_root=tmp_path,
        )
        assert "Why it failed" in q
        assert "expected 2024, actual 2025" in q

    def test_includes_the_rollout_transcript(self, tmp_path):
        from src.loop.helpers import build_proposer_query

        q = build_proposer_query([self._outcome()], "", project_root=tmp_path)
        assert "NameError" in q

    def test_includes_successes_section(self, tmp_path):
        from src.loop.helpers import build_proposer_query

        wins = [
            self._outcome(score=1.0, question="Easy one", answer="42", category="medium"),
        ]
        q = build_proposer_query(
            [self._outcome()], "", project_root=tmp_path, successes=wins
        )
        assert "What Already Works" in q
        assert "Easy one" in q
        assert "1 sample(s) passed" in q

    def test_no_successes_section_when_none_passed(self, tmp_path):
        from src.loop.helpers import build_proposer_query

        q = build_proposer_query([self._outcome()], "", project_root=tmp_path)
        assert "What Already Works" not in q

    def test_warns_against_theorising_about_the_harness(self, tmp_path):
        """The 0% collapse came from a skill built on an invented scorer theory."""
        from src.loop.helpers import build_proposer_query

        q = build_proposer_query([self._outcome()], "", project_root=tmp_path)
        assert "Do NOT theorise" in q

    def test_legacy_tuple_input_still_works(self, tmp_path):
        from src.loop.helpers import build_proposer_query

        q = build_proposer_query(
            [(_trace(), "answer_x", "truth_y", "cat")], "", project_root=tmp_path
        )
        assert "answer_x" in q
        assert "truth_y" in q
        assert "Failure" in q

    def test_question_is_clipped(self, tmp_path):
        from src.loop.helpers import build_proposer_query

        q = build_proposer_query(
            [self._outcome(question="Q" * 10_000)], "", project_root=tmp_path
        )
        assert "chars]" in q
        assert "Q" * 9_000 not in q

    def test_max_failures_truncation_still_applies(self, tmp_path):
        from src.loop.helpers import build_proposer_query

        outs = [self._outcome(question=f"problem number {i}") for i in range(5)]
        q = build_proposer_query(outs, "", truncation_level=2, project_root=tmp_path)
        # Level 2 keeps at most 2 failures.
        assert "problem number 0" in q
        assert "problem number 4" not in q


class TestLiveCodeBenchDiagnoser:
    """The diagnoser must agree with the scorer and explain the difference."""

    GT = '[{"input": "1", "output": "2"}, {"input": "2", "output": "4"}]'

    @pytest.mark.parametrize(
        "predicted",
        [
            "I think the answer is probably two.",          # no code at all
            "```python\nprint('nope')\n```",                 # wrong output
            "```python\nraise ValueError('boom')\n```",      # crashes
            "```python\nn=int(input())\nprint(n*2)\n```",    # correct
        ],
    )
    def test_score_matches_plain_scorer(self, predicted, monkeypatch):
        monkeypatch.setenv("LCB_SANDBOX_BACKEND", "subprocess")
        from src.evaluation.livecodebench import (
            diagnose_livecodebench,
            score_livecodebench,
        )

        plain = score_livecodebench("", self.GT, predicted)
        diag = diagnose_livecodebench("", self.GT, predicted)
        assert diag.score == plain, f"diagnoser disagrees with scorer for {predicted!r}"

    def test_explains_missing_code(self):
        from src.evaluation.livecodebench import diagnose_livecodebench

        d = diagnose_livecodebench("", self.GT, "The answer is two.")
        assert d.score == 0.0
        assert "No Python could be extracted" in d.detail

    def test_explains_wrong_output_with_expected_and_actual(self, monkeypatch):
        monkeypatch.setenv("LCB_SANDBOX_BACKEND", "subprocess")
        from src.evaluation.livecodebench import diagnose_livecodebench

        d = diagnose_livecodebench("", self.GT, "```python\nprint(99)\n```")
        assert d.score == 0.0
        assert "expected:" in d.detail and "actual:" in d.detail
        assert "99" in d.detail

    def test_reports_partial_credit(self, monkeypatch):
        monkeypatch.setenv("LCB_SANDBOX_BACKEND", "subprocess")
        from src.evaluation.livecodebench import diagnose_livecodebench

        # Right for input 1, wrong for input 2.
        code = "```python\nn=int(input())\nprint(2 if n==1 else 999)\n```"
        d = diagnose_livecodebench("", self.GT, code)
        assert d.score == 0.0           # pass@1 is all-or-nothing
        assert d.partial == 0.5         # but the proposer can see it was close
        assert "Passed 1 of 2" in d.detail

    def test_reports_all_passed(self, monkeypatch):
        monkeypatch.setenv("LCB_SANDBOX_BACKEND", "subprocess")
        from src.evaluation.livecodebench import diagnose_livecodebench

        d = diagnose_livecodebench("", self.GT, "```python\nn=int(input())\nprint(n*2)\n```")
        assert d.score == 1.0
        assert "All 2 test case(s) passed" in d.detail

    def test_unparseable_test_cases_are_flagged_as_dataset_problems(self):
        from src.evaluation.livecodebench import diagnose_livecodebench

        d = diagnose_livecodebench("", "not json at all", "```python\nprint(1)\n```")
        assert d.score == 0.0
        assert "do not propose a skill" in d.detail


class TestEditCooldown:
    """Iterations 7-11 of livecodebench job 7005 were all edits to one skill."""

    def _cd(self, threshold=2):
        from src.loop.protected_skills import EditCooldown

        return EditCooldown(threshold=threshold)

    def test_one_discarded_edit_does_not_block(self):
        c = self._cd()
        c.record("stdin-input-rule", improved=False)
        assert c.blocked() == set()

    def test_blocks_after_threshold_consecutive_discards(self):
        c = self._cd()
        c.record("stdin-input-rule", improved=False)
        c.record("stdin-input-rule", improved=False)
        assert c.blocked() == {"stdin-input-rule"}

    def test_a_successful_edit_resets_the_count(self):
        c = self._cd()
        c.record("s", improved=False)
        c.record("s", improved=True)
        c.record("s", improved=False)
        assert c.blocked() == set(), "a skill still improving must never be blocked"

    def test_creates_are_ignored(self):
        c = self._cd()
        for _ in range(5):
            c.record(None, improved=False)
        assert c.blocked() == set()

    def test_counts_are_per_skill(self):
        c = self._cd()
        c.record("a", improved=False)
        c.record("b", improved=False)
        assert c.blocked() == set()
        c.record("a", improved=False)
        assert c.blocked() == {"a"}

    def test_threshold_zero_disables(self):
        c = self._cd(threshold=0)
        for _ in range(9):
            c.record("s", improved=False)
        assert c.blocked() == set()

    def test_env_configures_threshold(self, monkeypatch):
        from src.loop.protected_skills import cooldown_threshold

        monkeypatch.setenv("EVOSKILL_EDIT_COOLDOWN", "5")
        assert cooldown_threshold() == 5
        monkeypatch.setenv("EVOSKILL_EDIT_COOLDOWN", "not-a-number")
        assert cooldown_threshold() == 2  # falls back rather than crashing the run
        monkeypatch.delenv("EVOSKILL_EDIT_COOLDOWN")
        assert cooldown_threshold() == 2

    def test_is_protected_honours_extra(self):
        from src.loop.protected_skills import is_protected

        assert is_protected("x", extra={"x"})
        assert not is_protected("x", extra=set())
        assert not is_protected(None, extra={"x"})
        assert is_protected("brainstorming")  # permanent protection still applies

    def test_replays_job_7005_edit_spiral(self):
        """iter 7 edit kept, then 8/9/10 discarded -> blocked before 10."""
        c = self._cd()
        c.record("stdin-input-rule", improved=True)    # iter 7: tied best, kept
        assert c.blocked() == set()
        c.record("stdin-input-rule", improved=False)   # iter 8: 40%, discarded
        assert c.blocked() == set()
        c.record("stdin-input-rule", improved=False)   # iter 9: 40%, discarded
        assert c.blocked() == {"stdin-input-rule"}     # iters 10 and 11 reclaimed

    def test_cooldown_skills_are_listed_as_not_editable(self, tmp_path):
        from src.loop.helpers import build_proposer_query

        skills = tmp_path / ".claude" / "skills"
        for name in ("stdin-input-rule", "other-skill"):
            (skills / name).mkdir(parents=True)
            (skills / name / "SKILL.md").write_text("x")

        q = build_proposer_query(
            [(_trace(), "a", "g", "easy")],
            "",
            project_root=tmp_path,
            extra_protected={"stdin-input-rule"},
        )
        assert "NOT editable right now" in q
        assert "further rewording is not the answer" in q
        # Still visible as active, and the other skill stays editable.
        assert "stdin-input-rule" in q
        assert "- other-skill" in q


class TestSamplesPerCategoryIsConfigurable:
    def test_evolution_config_exposes_it(self):
        from src.cli.config import EvolutionConfig

        assert EvolutionConfig().samples_per_category == 2
        assert EvolutionConfig(samples_per_category=4).samples_per_category == 4

    def test_loop_config_accepts_it(self):
        from src.loop.config import LoopConfig

        assert LoopConfig(samples_per_category=3).samples_per_category == 3

    def test_dead_failure_sample_count_field_is_gone(self):
        from src.loop.config import LoopConfig

        assert not hasattr(LoopConfig(), "failure_sample_count")
