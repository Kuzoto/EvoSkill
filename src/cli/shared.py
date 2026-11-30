"""Shared CLI helpers used by run/eval without importing the full run command."""

from __future__ import annotations

import asyncio
import hashlib
import os
from typing import TYPE_CHECKING

import pandas as pd

if TYPE_CHECKING:
    from src.cli.config import ProjectConfig


def load_and_split(cfg: ProjectConfig):
    from src.api.data_utils import stratified_split

    data = pd.read_csv(cfg.dataset_path)

    renames: dict[str, str] = {}
    if cfg.dataset.question_column != "question":
        renames[cfg.dataset.question_column] = "question"
    if cfg.dataset.ground_truth_column != "ground_truth":
        renames[cfg.dataset.ground_truth_column] = "ground_truth"
    if renames:
        data.rename(columns=renames, inplace=True)

    if cfg.dataset.category_column and cfg.dataset.category_column in data.columns:
        if cfg.dataset.category_column != "category":
            data.rename(columns={cfg.dataset.category_column: "category"}, inplace=True)
    elif "category" not in data.columns:
        data["category"] = "default"

    # An explicit `split` column (values train/val/test) overrides ratio
    # splitting. Ratios cannot reproduce an externally-defined membership, so
    # this is what lets EvoSkill score exactly the same items as another
    # framework — see SkillFT/scripts/build_aligned_dataset.py.
    if "split" in data.columns:
        return carve_skill_val(*_explicit_split(data))

    train_pools, val_data, test_data = stratified_split(
        data,
        train_ratio=cfg.dataset.train_ratio,
        val_ratio=cfg.dataset.val_ratio,
    )
    return carve_skill_val(train_pools, val_data, test_data)


SKILL_VAL_RATIO_ENV = "EVOSKILL_SKILL_VAL_RATIO"
SKILL_VAL_SEED_ENV = "EVOSKILL_SKILL_VAL_SEED"


def _skill_val_rank(seed: int, question: str) -> str:
    """Stable per-item ordering key: independent of row order, controlled by the seed."""
    return hashlib.sha1(f"{seed}:{question}".encode("utf-8")).hexdigest()


def carve_skill_val(train_pools, val_data, test_data):
    """Hold a slice of train out for skill selection, when EVOSKILL_SKILL_VAL_RATIO is set.

    EvoSkill normally evolves against `val` and also reports progress on `val`, so skills
    are selected on the set used to read progress. With a ratio in (0, 1):

        evolve on    the train pool minus the carved slice
        select on    the carved slice   (returned as val_data — the evolution loop's set)
        progress on  the dataset's val  (returned as test_data — what `eval --test` reports)
        untouched    the dataset's test (dropped from this run entirely)

    The slice is drawn per category by a seeded hash of the question, so it is the same in
    a later eval job and does not depend on row order. Returns the triple unchanged when
    the ratio is unset or 0.
    """
    raw = os.environ.get(SKILL_VAL_RATIO_ENV, "").strip()
    if not raw:
        return train_pools, val_data, test_data
    ratio = float(raw)
    if ratio == 0:
        return train_pools, val_data, test_data
    if not 0 < ratio < 1:
        raise ValueError(f"{SKILL_VAL_RATIO_ENV} must be between 0 and 1, got {ratio}")
    seed = int(os.environ.get(SKILL_VAL_SEED_ENV, "42") or 42)

    kept: dict[str, list[tuple[str, str]]] = {}
    skill_val: list[tuple[str, str, str]] = []
    for category, items in train_pools.items():
        ordered = sorted(items, key=lambda qa: _skill_val_rank(seed, qa[0]))
        # at least one per category, and never leave a category's train pool empty
        n = min(max(1, round(len(ordered) * ratio)), max(0, len(ordered) - 1))
        for question, answer in ordered[:n]:
            skill_val.append((question, answer, category))
        if ordered[n:]:
            kept[category] = ordered[n:]
    if not skill_val:
        raise ValueError(
            f"{SKILL_VAL_RATIO_ENV}={ratio} carved no items — train pool too small"
        )
    return kept, skill_val, val_data


def _explicit_split(data):
    """Build the (train_pools, val_data, test_data) triple from a `split` column.

    Shapes match stratified_split: train_pools maps category -> [(q, a)],
    val/test are [(q, a, category)]. Rows whose split is anything other than
    train/val/test are ignored.
    """
    train_pools: dict[str, list[tuple[str, str]]] = {}
    val_data: list[tuple[str, str, str]] = []
    test_data: list[tuple[str, str, str]] = []

    for _, row in data.iterrows():
        split = str(row.get("split", "")).strip().lower()
        question = str(row["question"])
        answer = str(row["ground_truth"])
        category = str(row.get("category", "default"))
        if split == "train":
            train_pools.setdefault(category, []).append((question, answer))
        elif split == "val":
            val_data.append((question, answer, category))
        elif split == "test":
            test_data.append((question, answer, category))

    if not val_data:
        raise ValueError(
            "dataset has a `split` column but no rows marked val — "
            "EvoSkill evaluates on the val split"
        )
    return train_pools, val_data, test_data


def infer_provider(model: str) -> str:
    """Infer the LLM provider from the configured model name."""
    normalized = model.strip()
    if normalized.startswith("openrouter/"):
        return "openrouter"
    if normalized.startswith("anthropic/"):
        return "anthropic"
    if normalized.startswith("openai/"):
        return "openai"
    if normalized.startswith("google/"):
        return "google"
    if model.startswith("claude"):
        return "anthropic"
    if model.startswith(("gpt-", "o1", "o3", "o4")):
        return "openai"
    if model.startswith("gemini"):
        return "google"
    return "anthropic"


def _normalize_provider_model(provider: str, model: str) -> str:
    """Strip provider prefixes that the downstream SDKs do not expect."""
    normalized = model.strip()

    if provider == "openrouter" and normalized.startswith("openrouter/"):
        return normalized[len("openrouter/") :]
    if provider == "anthropic" and normalized.startswith("anthropic/"):
        return normalized[len("anthropic/") :]
    if provider == "openai" and normalized.startswith("openai/"):
        return normalized[len("openai/") :]
    if provider == "google" and normalized.startswith("google/"):
        return normalized[len("google/") :]

    return normalized


async def call_llm(provider: str, model: str, prompt: str) -> str:
    """Call the requested LLM provider and return the raw text response."""
    from src.harness.provider_auth import ensure_provider_api_key

    provider = provider.strip().lower()
    normalized_model = _normalize_provider_model(provider, model)
    api_key = ensure_provider_api_key(provider)

    if provider == "anthropic":
        import anthropic

        client = anthropic.AsyncAnthropic(api_key=api_key)
        response = await client.messages.create(
            model=normalized_model,
            max_tokens=16,
            messages=[{"role": "user", "content": prompt}],
        )
        return response.content[0].text

    if provider == "openai":
        try:
            import openai
        except ImportError as exc:
            raise RuntimeError(
                "openai package not installed. Run: uv add openai"
            ) from exc

        client = openai.AsyncOpenAI(api_key=api_key)
        response = await client.chat.completions.create(
            model=normalized_model,
            max_tokens=16,
            messages=[{"role": "user", "content": prompt}],
        )
        return response.choices[0].message.content

    if provider == "openrouter":
        try:
            import openai
        except ImportError as exc:
            raise RuntimeError(
                "openai package not installed. Run: uv add openai"
            ) from exc

        default_headers: dict[str, str] = {}
        if referer := os.environ.get("OPENROUTER_HTTP_REFERER"):
            default_headers["HTTP-Referer"] = referer
        if title := (os.environ.get("OPENROUTER_APP_TITLE") or os.environ.get("OPENROUTER_TITLE")):
            default_headers["X-OpenRouter-Title"] = title

        client = openai.AsyncOpenAI(
            base_url="https://openrouter.ai/api/v1",
            api_key=api_key,
            default_headers=default_headers or None,
        )
        response = await client.chat.completions.create(
            model=normalized_model,
            max_tokens=16,
            messages=[{"role": "user", "content": prompt}],
        )
        return response.choices[0].message.content

    if provider == "google":
        try:
            from google import genai
        except ImportError as exc:
            raise RuntimeError(
                "google-genai package not installed. Run: uv add google-genai"
            ) from exc

        client = genai.Client(api_key=api_key)
        response = await client.aio.models.generate_content(model=normalized_model, contents=prompt)
        return response.text

    raise ValueError(f"Unknown provider: {provider}")


def make_scorer(cfg: ProjectConfig):
    from src.loop.runner import _score_multi_tolerance

    if cfg.scorer.type == "exact":

        def exact(question: str, predicted: str, ground_truth: str) -> float:
            return (
                1.0
                if str(predicted).strip().lower()
                == str(ground_truth).strip().lower()
                else 0.0
            )

        return exact

    if cfg.scorer.type == "multi_tolerance":
        return _score_multi_tolerance

    if cfg.scorer.type == "llm":
        rubric = cfg.scorer.rubric or "Award 1.0 if correct, 0.0 if wrong."
        model = cfg.scorer.model or "claude-sonnet-4-6"
        provider = cfg.scorer.provider or infer_provider(model)

        async def llm_score(question: str, predicted: str, ground_truth: str) -> float:
            prompt = (
                f"Question: {question}\n"
                f"Expected: {ground_truth}\n"
                f"Got: {predicted}\n\n"
                f"Rubric: {rubric}\n\n"
                "Reply with only a number between 0.0 and 1.0."
            )
            try:
                text = await call_llm(provider, model, prompt)
                return float(text.strip())
            except ValueError:
                import logging
                logging.getLogger(__name__).warning(
                    "LLM scorer: could not parse response as float: %r", text
                )
                return 0.0
            except Exception as exc:
                import logging
                logging.getLogger(__name__).error(
                    "LLM scorer failed (%s: %s) — returning 0.0",
                    type(exc).__name__, exc,
                )
                return 0.0

        def llm_scorer(question: str, predicted: str, ground_truth: str) -> float:
            coro = llm_score(question, predicted, ground_truth)
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                # No running loop — safe to use asyncio.run()
                return asyncio.run(coro)
            else:
                # Inside a running loop (e.g. SelfImprovingLoop) —
                # run in a separate thread with its own event loop
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    return pool.submit(asyncio.run, coro).result()

        return llm_scorer

    if cfg.scorer.type == "script":
        import shlex
        import subprocess

        if not cfg.scorer.command:
            raise ValueError(
                "scorer.type is 'script' but scorer.command is not set in config.toml"
            )

        def script_scorer(question: str, predicted: str, ground_truth: str) -> float:
            # Use Template-style substitution to avoid KeyError on { } in answers
            cmd = cfg.scorer.command.replace("{predicted}", predicted).replace("{expected}", ground_truth)
            try:
                result = subprocess.run(
                    shlex.split(cmd), capture_output=True, text=True, timeout=30,
                )
            except subprocess.TimeoutExpired:
                import logging
                logging.getLogger(__name__).warning(
                    "Script scorer timed out (30s): %s", cmd[:120],
                )
                return 0.0
            try:
                return float(result.stdout.strip())
            except ValueError:
                return 0.0

        return script_scorer

    if cfg.scorer.type == "mcq":
        # Lettered multiple choice (LiveMathematicianBench): grades exactly like
        # SkillOpt's evaluator so both frameworks agree on every item.
        from src.evaluation.mcq_scorer import score_mcq

        return score_mcq

    if cfg.scorer.type == "officeqa_em":
        # OfficeQA graded like SkillOpt's evaluator (normalized exact match, no
        # tolerance), for runs aligned with SkillOpt (bench officeqa-skillopt).
        from src.evaluation.officeqa_em_scorer import score_officeqa_em

        return score_officeqa_em

    if cfg.scorer.type == "spreadsheetbench":
        # SpreadsheetBench adapted to EvoSkill's text-answer contract: the agent reports the
        # values at the task's answer range and they are compared with the official value
        # semantics. Built by SkillFT/scripts/build_spreadsheetbench_dataset.py — see that
        # script on why this is not the official write-a-workbook protocol.
        from src.evaluation.spreadsheetbench_scorer import score_spreadsheetbench

        return score_spreadsheetbench

    if cfg.scorer.type == "livecodebench":
        # ground_truth must be the JSON test-case list, i.e. point
        # [dataset].ground_truth_column at `public_test_cases` in
        # .dataset/livecodebench_v6.csv. Set LCB_SANDBOX_BACKEND=subprocess on
        # hosts without Docker (ARC compute nodes).
        from src.evaluation.livecodebench import score_livecodebench

        def lcb_scorer(question: str, predicted: str, ground_truth: str) -> float:
            return score_livecodebench(question, str(ground_truth), str(predicted))

        return lcb_scorer

    return _score_multi_tolerance


def make_diagnoser(cfg: ProjectConfig):
    """Return a diagnosing scorer for this benchmark, or None if it has none.

    A diagnoser scores a sample AND explains the result, so the evolve loop can
    tell the skill proposer *why* a training sample failed. Only benchmarks that
    genuinely learn something while scoring have one: livecodebench executes the
    program and knows which test broke and what it printed, whereas a
    string-comparison scorer has nothing to add beyond the expected/actual pair
    the proposer is already shown.

    The returned callable takes the same argument order as ``make_scorer``'s
    ``(question, predicted, ground_truth)`` and returns a ``Diagnosis`` whose
    ``score`` matches what ``make_scorer`` returns for the same inputs.
    """
    if cfg.scorer.type == "livecodebench":
        from src.evaluation.livecodebench import diagnose_livecodebench

        def lcb_diagnoser(question: str, predicted: str, ground_truth: str):
            return diagnose_livecodebench(question, str(ground_truth), str(predicted))

        return lcb_diagnoser

    return None
