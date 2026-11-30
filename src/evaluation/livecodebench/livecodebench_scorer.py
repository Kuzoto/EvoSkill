import os
import re
import json
from llm_sandbox import SandboxSession


# Regex to extract code from markdown code blocks
CODE_EXTRACTION_REGEX = r"(?<=```python\n)((?:\n|.)+?)(?=\n```)"


def extract_code(response: str) -> str | None:
    """Extract Python code from the agent's response.

    Args:
        response: The full response text from the agent

    Returns:
        Extracted Python code or None if no code found
    """
    match = re.search(CODE_EXTRACTION_REGEX, response, re.MULTILINE)
    if match:
        return match.group(1).strip()

    # Fall back to any fenced block, then to the bare response.
    #
    # Requiring a literal ```python fence made this scorer measure fence
    # compliance rather than algorithmic ability. In job 6777 the evolved skill
    # "competitive-programming-output-format" instructed the agent to emit raw
    # code with no fence; its programs were correct and identical to the
    # baseline's, but extract_code returned None and scored every one 0.0, so
    # iterations 1-4 recorded 0-5% against a 40% baseline. The evolve loop then
    # optimised against that artifact instead of against correctness.
    match = re.search(r"```[a-zA-Z0-9_+-]*\n((?:\n|.)+?)(?=\n```)", response, re.MULTILINE)
    if match:
        candidate = match.group(1).strip()
        if _is_python(candidate):
            return candidate

    candidate = response.strip()
    if candidate and _is_python(candidate):
        return candidate
    return None


def _is_python(text: str) -> bool:
    """True if ``text`` parses as a Python module.

    Gates the unfenced fallbacks so prose is never handed to the sandbox as a
    program -- a wrong answer still scores 0.0, it just does so because the code
    is wrong rather than because it lacked a fence.
    """
    import ast

    try:
        ast.parse(text)
    except (SyntaxError, ValueError):
        return False
    return True


def run_code_with_input(
    code: str, test_input: str, timeout: int = 5
) -> tuple[bool, str]:
    """Execute Python code with given input in a secure sandbox.

    Args:
        code: Python code to execute
        test_input: Input to provide via stdin
        timeout: Execution timeout in seconds

    Returns:
        Tuple of (success, output/error)
    """
    try:
        # Wrap code to read from stdin and handle input
        wrapped_code = f"""
import sys
from io import StringIO

# Mock stdin with test input
sys.stdin = StringIO({repr(test_input)})

# Execute the user's code
{code}
"""

        # LCB_SANDBOX_BACKEND selects the executor:
        #   docker (default) | podman | kubernetes | micromamba -> llm_sandbox
        #   subprocess -> plain `python -c` with a timeout, for hosts without a
        #   container runtime (ARC Slurm compute nodes).
        backend = os.environ.get("LCB_SANDBOX_BACKEND", "docker").strip().lower()
        if backend == "subprocess":
            import subprocess
            import sys as _sys

            try:
                proc = subprocess.run(
                    [_sys.executable, "-c", wrapped_code],
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired:
                return False, f"timeout after {timeout}s"
            if proc.returncode == 0:
                return True, proc.stdout.strip()
            return False, proc.stderr.strip()

        with SandboxSession(
            lang="python",
            backend=backend,
            keep_template=False,
            verbose=False,
        ) as session:
            result = session.run(wrapped_code)

            if result.exit_code == 0:
                return True, result.stdout.strip()
            else:
                return False, result.stderr.strip()

    except Exception as e:
        return False, str(e)


def _parse_test_cases(ground_truth: str) -> list | None:
    """Parse the test-case JSON, which may be double-encoded. None if unusable."""
    try:
        test_cases = json.loads(ground_truth)
        # Handle double-encoded JSON (string -> string -> list)
        if isinstance(test_cases, str):
            test_cases = json.loads(test_cases)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(test_cases, list) or not test_cases:
        return None
    return test_cases


def _run_test_cases(code: str, test_cases: list, timeout: int = 5) -> list[dict]:
    """Run every test case once, keeping what happened.

    Returns one record per test with the input, the expected output, what the
    program actually produced (stdout on success, stderr on a non-zero exit),
    and whether it matched. Both ``score_livecodebench`` and
    ``diagnose_livecodebench`` are built on this so a score and its explanation
    can never disagree, and so explaining a failure costs no extra execution.
    """
    outcomes = []
    for test_case in test_cases:
        test_input = test_case.get("input", "")
        expected_output = test_case.get("output", "").strip()
        success, actual_output = run_code_with_input(code, test_input, timeout=timeout)
        outcomes.append(
            {
                "input": test_input,
                "expected": expected_output,
                "actual": actual_output,
                "ran": success,
                "passed": bool(success and actual_output == expected_output),
            }
        )
    return outcomes


def score_livecodebench(question: str, ground_truth: str, predicted: str) -> float:
    """Score a LiveCodeBench solution using pass@1 evaluation.

    Args:
        question: The problem statement (text only, not JSON)
        ground_truth: JSON string containing test cases
        predicted: The agent's response containing code

    Returns:
        1.0 if all test cases pass, 0.0 otherwise
    """
    code = extract_code(predicted)
    if not code:
        return 0.0

    test_cases = _parse_test_cases(ground_truth)
    if test_cases is None:
        return 0.0

    outcomes = _run_test_cases(code, test_cases)
    # Pass@1: all tests must pass
    return 1.0 if all(o["passed"] for o in outcomes) else 0.0


def _clip(text: str, limit: int = 400) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit]}...[+{len(text) - limit} chars]"


def diagnose_livecodebench(question: str, ground_truth: str, predicted: str) -> "Diagnosis":
    """Score a solution AND report why it scored that way.

    This is the same evaluation ``score_livecodebench`` performs, with the
    evidence kept instead of discarded: whether code could be extracted at all,
    and for each test case the input, the expected output and what the program
    actually printed or raised.

    The proposer needs this to distinguish the failure modes that look identical
    through a bare 0.0 -- no code in the response, a crash on every input, a
    wrong answer on one edge case, or a timeout. Without it, "correct-looking
    code marked wrong" has only one coherent explanation, and the proposer
    reliably invents a theory about the harness; see
    src/harness/transcript.py for what that produced on this benchmark.
    """
    from ..diagnostics import Diagnosis

    code = extract_code(predicted)
    if not code:
        return Diagnosis(
            score=0.0,
            partial=0.0,
            detail=(
                "No Python could be extracted from the response. The scorer looks for a "
                "```python fence, then any fenced block that parses as Python, then the "
                "bare response if it parses as Python. The response satisfied none of "
                "these, so nothing was executed and the score is 0.0 regardless of "
                "whether the intended algorithm was right."
            ),
        )

    test_cases = _parse_test_cases(ground_truth)
    if test_cases is None:
        return Diagnosis(
            score=0.0,
            detail=(
                "The test cases for this question could not be parsed, so the sample "
                "could not be judged. This is a dataset problem, not an agent problem -- "
                "do not propose a skill based on this sample."
            ),
        )

    outcomes = _run_test_cases(code, test_cases)
    n_pass = sum(1 for o in outcomes if o["passed"])
    n = len(outcomes)
    score = 1.0 if n_pass == n else 0.0

    if score == 1.0:
        return Diagnosis(
            score=1.0,
            partial=1.0,
            detail=f"All {n} test case(s) passed.",
            meta={"passed": n_pass, "total": n},
        )

    lines = [f"Passed {n_pass} of {n} test case(s). Failures:"]
    shown = 0
    for i, o in enumerate(outcomes, 1):
        if o["passed"]:
            continue
        if shown >= 3:
            lines.append(f"  (+{n - n_pass - shown} more failing test case(s))")
            break
        if not o["ran"]:
            lines.append(
                f"  test {i}: program did not complete.\n"
                f"    input:    {_clip(o['input'])}\n"
                f"    expected: {_clip(o['expected'])}\n"
                f"    error:    {_clip(o['actual'])}"
            )
        else:
            lines.append(
                f"  test {i}: wrong output.\n"
                f"    input:    {_clip(o['input'])}\n"
                f"    expected: {_clip(o['expected'])}\n"
                f"    actual:   {_clip(o['actual'])}"
            )
        shown += 1

    return Diagnosis(
        score=score,
        partial=n_pass / n if n else 0.0,
        detail="\n".join(lines),
        meta={"passed": n_pass, "total": n},
    )
