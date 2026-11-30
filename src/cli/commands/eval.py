"""evoskill eval — evaluate the best skills on the validation set."""

from __future__ import annotations

import asyncio
from pathlib import Path

import click
from rich.console import Console
from rich.table import Table

console = Console()


@click.command('eval')
@click.option('--verbose', is_flag=True, default=False, help='Show per-question results.')
@click.option('--test', is_flag=True, default=False, help='Evaluate on the held-out test set instead of validation.')
@click.option('--train', 'use_train', is_flag=True, default=False,
              help='Evaluate on the train pool instead of validation. For mining preference '
                   'data (DPO/SDPO) from the split the policy is allowed to learn from, '
                   'leaving val for progress and test for final numbers.')
@click.option('--baseline', is_flag=True, default=False, help='Evaluate the baseline (no evolved skills).')
@click.option('--program', 'program', type=str, default=None,
              help='Evaluate a specific program instead of the frontier best. Accepts a '
                   "program name ('iter-skill-3'), a full branch ('program/iter-skill-3'), "
                   "or any git ref -- a tag ('discarded/iter-skill-23') or commit sha. Use "
                   'this when the program you want to measure is not the highest-scoring '
                   'one, e.g. to evaluate a 2-skill program that lost to a 1-skill program, '
                   'or when the recorded scores were produced by a scorer you have since fixed.')
@click.option('--config', 'config_path', type=click.Path(dir_okay=False, path_type=Path),
              default=None, help='Load a specific config TOML file.')
def eval_cmd(verbose: bool, test: bool, use_train: bool, baseline: bool,
              program: str | None, config_path: Path | None):
    """Evaluate the best skills on the validation set."""
    from src.harness import Agent, set_sdk
    from src.harness.skill_mode import get_skill_mode, set_skill_mode
    from src.agent_profiles.base_agent.base_agent import make_base_agent_options
    from src.cli.config import load_config
    from src.cli.shared import load_and_split, make_scorer
    from src.evaluation import evaluate_agent_parallel
    from src.registry import ProgramManager
    from src.schemas import AgentResponse
    cfg = load_config(config_path=config_path)
    sdk = cfg.harness.name
    set_sdk(sdk)
    set_skill_mode(cfg.harness.skill_mode)

    if sdk == "openhands":
        console.print("  [yellow]Warning:[/yellow] OpenHands does not support native structured output.")
        console.print("  Using fallback JSON extraction which may be less reliable.\n")

    try:
        train_pools, val_data, test_data = load_and_split(cfg)
    except FileNotFoundError:
        console.print(f'[red]Error:[/red] Dataset not found at {cfg.dataset_path}')
        raise SystemExit(1)

    if test and use_train:
        console.print('[red]Error:[/red] pass at most one of --test and --train')
        raise SystemExit(1)
    if baseline and program:
        console.print('[red]Error:[/red] pass at most one of --baseline and --program')
        raise SystemExit(1)
    if use_train:
        # train_pools maps category -> [(question, answer), ...]; the train split is their
        # union, re-widened to the (question, answer, category) rows the evaluator expects.
        # Categories are walked in sorted order and duplicates dropped, so three repeat runs
        # see the same questions in the same order.
        seen: set = set()
        eval_data = []
        for category in sorted(train_pools):
            for question, answer in train_pools[category]:
                if question in seen:
                    continue
                seen.add(question)
                eval_data.append((question, answer, category))
        split_name = 'train'
    else:
        eval_data = test_data if test else val_data
        split_name = 'test' if test else 'val'

    manager = ProgramManager(cwd=cfg.project_root)
    if baseline:
        # `program/base` is only created by the run loop's INIT step, so a project that
        # has never been evolved has no branch to switch to — its working tree already is
        # the baseline (seeded skills, or none). Mirror the frontier path and carry on
        # instead of failing with "pathspec 'program/base' did not match any file(s)".
        if 'base' in manager.list_programs():
            manager.switch_to('base')
        else:
            # Name what the baseline actually is, since nothing pins it down: with
            # SEED_SKILLS=0 the run dir has no skills at all, and a hand-seeded dir has
            # whatever was copied in. Creating the branch here would instead freeze the
            # current tree as "base" for every later run, so this stays read-only.
            skills_dir = Path(cfg.project_root) / '.claude' / 'skills'
            present = sorted(p.name for p in skills_dir.iterdir()) if skills_dir.is_dir() else []
            console.print(
                '\n  No base program branch yet — evaluating the project as it stands '
                f"(skills present: {', '.join(present) if present else 'none'}).\n"
            )
        best = 'base (baseline)'
    elif program:
        # Explicit program selection. The frontier ranks by recorded score, so it
        # cannot reach a program that is genuinely better than its number says --
        # a 2-skill program that lost to a 1-skill one, or anything scored before
        # a scorer bug was fixed. Accept the name with or without the branch
        # prefix, and fall back to any git ref so discarded programs kept as tags
        # are reachable too.
        requested = program.strip()
        short = requested[len('program/'):] if requested.startswith('program/') else requested
        if short in manager.list_programs():
            manager.switch_to(short)
            best = short
        else:
            from src.registry.manager import ProgramManagerError
            try:
                manager.checkout_ref(requested)
            except ProgramManagerError as exc:
                console.print(f'[red]Error:[/red] {exc}')
                raise SystemExit(1)
            best = requested
        # Name the skills on the checked-out tree. Program selection is the step
        # where it is easiest to evaluate the wrong thing and not notice, and the
        # skill set is the only visible difference between two programs.
        skills_dir = Path(cfg.project_root) / '.claude' / 'skills'
        present = sorted(p.name for p in skills_dir.iterdir()) if skills_dir.is_dir() else []
        console.print(
            f"\n  Program [bold]{best}[/bold] checked out "
            f"(skills present: {', '.join(present) if present else 'none'})."
        )
    else:
        best = manager.get_best_from_frontier()
        if best:
            manager.switch_to(best)
        else:
            console.print('\n  No frontier found — evaluating base program.\n')
            best = 'base'

    console.print(f'\n  Evaluating [bold]{best}[/bold] on {len(eval_data)} {split_name} samples...\n')

    agent = Agent(
        make_base_agent_options(
            model=cfg.harness.model,
            data_dirs=cfg.harness.data_dirs,
            project_root=cfg.project_root,
        ),
        AgentResponse,
        timeout_seconds=cfg.harness.timeout_seconds,
        max_retries=cfg.harness.max_retries,
    )
    scorer = make_scorer(cfg)

    qa_data = [(q, a) for q, a, _ in eval_data]
    results = asyncio.run(
        evaluate_agent_parallel(agent, qa_data, max_concurrent=cfg.evolution.concurrency)
    )

    scores = []
    combined = []
    for r, (q, a) in zip(results, qa_data):
        got = r.trace.output.final_answer if r.trace and r.trace.output else ''
        s = scorer(q, got, a)
        scores.append(s)
        combined.append((q, a, got, s))

    accuracy = sum(1 for s in scores if s >= 0.8) / len(scores) if scores else 0.0

    if verbose:
        table = Table(box=None, pad_edge=False, show_header=True, header_style='bold')
        table.add_column('Question', max_width=50)
        table.add_column('Expected', max_width=20)
        table.add_column('Got', max_width=20)
        table.add_column('Score', width=7)
        for q, a, got, s in combined:
            style = 'green' if s >= 0.8 else 'red'
            table.add_row(q[:50], a[:20], (got or '—')[:20], f'{s:.0%}', style=style)
        console.print(table)

    n_correct = sum(1 for s in scores if s >= 0.8)
    console.print(f'  Accuracy: [bold]{accuracy:.1%}[/bold]  ({n_correct}/{len(scores)} correct)\n')
