"""Re-rank the labelled jobs with the current prompt and model; print the metrics and the change.

    uv run python -m evals.run_eval                     # one eval, saved to eval_result
    uv run python -m evals.run_eval --repeat 3          # average each job's score over 3 rankings
    uv run python -m evals.run_eval --noise-check       # the same eval twice: the noise floor
    uv run python -m evals.run_eval --model gpt-5.4-nano --no-save

The eval set is every labelled job that passes the CURRENT rule filter. Those are re-ranked
through the real ranker (pipeline/rank.rank_jobs, RANK_OPTIONS) with the current profile;
nothing is written to ranking, so production scores never change. Labelled jobs the filter
rejects are reported on their own line: how many of them you would have applied to.

Columns:
- now: this run; stored: the scores already in the database (jobs without one rank last);
- last: the previous saved eval; change: now - last, marked "~ (noise)" when it is no bigger
  than the latest noise check's difference for the same model and --repeat.

Prints counts and metrics only, never titles. Each run costs about $0.002 per job per repeat
(gpt-5.4-mini); the token budget caps it like a normal run.
"""

import argparse
import asyncio
import hashlib
import inspect
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from openai import AsyncOpenAI
from sqlalchemy.orm import Session

from evals import store
from evals.common import EvalError, companies, current_profile
from evals.metrics import METRICS, WOULD_APPLY, all_metrics, rank_order
from evals.store import EVAL, NOISE, Key, StoredJob
from jobagent.core.http import PoliteClient
from jobagent.core.llm import LlmLedger
from jobagent.core.models import Company
from jobagent.core.settings import Settings
from jobagent.core.tokens import Tokenizer, ensure_encoding_file, load_tokenizer
from jobagent.db.session import make_engine
from jobagent.jobs.run import RANK_OPTIONS
from jobagent.pipeline import rank
from jobagent.pipeline.filter import passes
from jobagent.pipeline.profile_schema import CandidateProfile

MIN_LABELS = 10
NOISE_MARK = "~ (noise)"


def prompt_hash() -> str:
    """Changes whenever the ranking prompt or its options change: the rubric, the code that builds
    the messages, and RANK_OPTIONS. 12 hex characters."""
    parts = [
        rank.RUBRIC,
        inspect.getsource(rank.build_messages),
        inspect.getsource(rank.profile_message),
        inspect.getsource(rank.job_message),
        json.dumps(RANK_OPTIONS, sort_keys=True),
    ]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:12]


# --- the eval set --------------------------------------------------------------------------------


@dataclass(frozen=True)
class EvalSet:
    jobs: list[StoredJob]  # labelled jobs that pass the current filter: the ones re-ranked
    grades: dict[Key, int]  # their labels
    rejected_labelled: int  # labelled jobs the current filter rejects
    rejected_would_apply: int
    missing: int  # labels whose job is gone from the database or whose company left the registry


def eval_set(
    labels: Mapping[Key, int], jobs: Mapping[Key, StoredJob], registry: Mapping[str, Company]
) -> EvalSet:
    kept: list[StoredJob] = []
    rejected = rejected_yes = missing = 0
    for key in sorted(labels):
        stored = jobs.get(key)
        company = registry.get(key[0])
        if stored is None or company is None:
            missing += 1
        elif passes(stored.job, company)[0]:
            kept.append(stored)
        else:
            rejected += 1
            rejected_yes += labels[key] >= WOULD_APPLY
    return EvalSet(kept, {j.key: labels[j.key] for j in kept}, rejected, rejected_yes, missing)


# --- scoring -------------------------------------------------------------------------------------


@dataclass
class Scoring:
    scores: dict[Key, float]  # mean score over the repeats
    fallbacks: int = 0  # rankings that fell back to the rule score (the metrics are then not clean)


async def score(
    client: AsyncOpenAI,
    jobs: Sequence[StoredJob],
    registry: Mapping[str, Company],
    profile: CandidateProfile,
    effective_hash: str,
    *,
    model: str,
    tokenizer: Tokenizer,
    budget: rank.TokenBudget,
    ledger: LlmLedger,
    repeat: int,
) -> Scoring:
    """Each job's score from the real ranker, averaged over `repeat` rankings."""
    inputs = [rank.RankInput(j.job_id, j.job, registry[j.job.company_slug]) for j in jobs]
    totals: dict[Key, float] = defaultdict(float)
    fallbacks = 0
    for _ in range(repeat):
        results = await rank.rank_jobs(
            client,
            inputs,
            profile,
            model=model,
            cache_key=f"rank:{effective_hash[:16]}",
            tokenizer=tokenizer,
            budget=budget,
            ledger=ledger,
            options=RANK_OPTIONS,
        )
        for stored, result in zip(jobs, results, strict=True):
            totals[stored.key] += result.score
            fallbacks += result.fallback is not None
    return Scoring({key: total / repeat for key, total in totals.items()}, fallbacks)


def metrics_for(scores: Mapping[Key, float], grades: Mapping[Key, int]) -> dict[str, float | None]:
    return all_metrics(rank_order(scores), grades)


def stored_metrics(
    session: Session, evalset: EvalSet, effective_hash: str
) -> tuple[dict[str, float | None], int]:
    """Metrics on the scores already stored; jobs without one rank last. Returns (metrics, missing)."""
    found = store.stored_scores(session, (j.job_id for j in evalset.jobs), effective_hash)
    scores = {j.key: float(found.get(j.job_id, -1)) for j in evalset.jobs}
    return metrics_for(scores, evalset.grades), sum(j.job_id not in found for j in evalset.jobs)


# --- output --------------------------------------------------------------------------------------

Metrics = Mapping[str, float | None]


def _num(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def change_cell(now: float | None, last: float | None, floor: float | None) -> str:
    """now - last, marked as noise when no bigger than the noise floor."""
    if now is None or last is None:
        return "n/a"
    delta = now - last
    text = f"{delta:+.3f}"
    if floor is not None and abs(delta) <= floor + 1e-9:
        text += f"  {NOISE_MARK}"
    return text


def table(columns: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    widths = [max(len(columns[i]), *(len(r[i]) for r in rows)) for i in range(len(columns))]
    fmt = lambda cells: "  ".join(c.ljust(w) for c, w in zip(cells, widths, strict=True)).rstrip()  # noqa: E731
    return [fmt(columns), *(fmt(r) for r in rows)]


def eval_table(now: Metrics, stored: Metrics, last: Metrics | None, floor: Metrics | None) -> list[str]:
    rows = []
    for name in METRICS:
        previous = last.get(name) if last is not None else None
        noise = floor.get(name) if floor is not None else None
        change = change_cell(now[name], previous, noise) if last is not None else "-"
        rows.append([name, _num(now[name]), _num(stored[name]), _num(previous) if last else "-", change])
    return table(["metric", "now", "stored", "last", "change"], rows)


def noise_floor(first: Metrics, second: Metrics) -> dict[str, float | None]:
    return {
        name: None if first[name] is None or second[name] is None else abs(first[name] - second[name])  # type: ignore[operator]
        for name in METRICS
    }


def noise_table(first: Metrics, second: Metrics, floor: Metrics) -> list[str]:
    rows = [[n, _num(first[n]), _num(second[n]), _num(floor[n])] for n in METRICS]
    return table(["metric", "run 1", "run 2", "noise floor"], rows)


def grade_text(grades: Mapping[Key, int]) -> str:
    counts = Counter(grades.values())
    return f"{counts[2]} would apply, {counts[1]} maybe, {counts[0]} no"


def filter_line(evalset: EvalSet) -> str:
    if not evalset.rejected_labelled:
        return "filter: no labelled job is filter-rejected (label.py --include-rejected adds some)"
    n, yes = evalset.rejected_labelled, evalset.rejected_would_apply
    return f"filter: {yes} of {n} rejected jobs labelled 'would apply'"


def cost_text(ledger: LlmLedger, fallbacks: int) -> str:
    unpriced = f", {ledger.unpriced} calls with no known price" if ledger.unpriced else ""
    return (
        f"cost ${ledger.cost_usd:.4f} ({len(ledger.calls)} calls, {fallbacks} rule-score fallbacks{unpriced})"
    )


def _cost(ledger: LlmLedger) -> Decimal | None:
    return None if ledger.unpriced else ledger.cost_usd


# --- the eval ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class EvalOptions:
    model: str
    repeat: int = 1
    noise_check: bool = False
    save: bool = True
    token_budget: int = rank.DEFAULT_TOKEN_BUDGET


@dataclass
class EvalReport:
    lines: list[str] = field(default_factory=list)
    code: int = 0
    saved_id: int | None = None


async def run_eval(
    session: Session,
    *,
    client: AsyncOpenAI,
    registry: Mapping[str, Company],
    profile: CandidateProfile,
    effective_hash: str,
    tokenizer: Tokenizer,
    options: EvalOptions,
) -> EvalReport:
    """The whole eval: build the set, re-rank, compare, save. Commits only eval_result."""
    report = EvalReport()
    grades = {key: row.label for key, row in store.labels(session).items()}
    evalset = eval_set(grades, store.jobs_for(session, grades), registry)
    head = f"eval: {len(evalset.jobs)} labelled jobs pass the filter ({grade_text(evalset.grades)})"
    if evalset.missing:
        head += f"; {evalset.missing} labels not found"
    report.lines.append(head)
    if len(evalset.jobs) < MIN_LABELS:
        report.lines.append(f"need at least {MIN_LABELS}: label more with `uv run python -m evals.label`")
        report.code = 1
        return report

    version = prompt_hash()
    report.lines.append(f"model {options.model}, prompt {version}, repeat {options.repeat}")
    ledger = LlmLedger()
    budget = rank.TokenBudget(options.token_budget)
    runs = 2 if options.noise_check else 1
    scorings = [
        await score(
            client,
            evalset.jobs,
            registry,
            profile,
            effective_hash,
            model=options.model,
            tokenizer=tokenizer,
            budget=budget,
            ledger=ledger,
            repeat=options.repeat,
        )
        for _ in range(runs)
    ]
    fallbacks = sum(s.fallbacks for s in scorings)
    results = [metrics_for(s.scores, evalset.grades) for s in scorings]
    relevant = sum(g >= WOULD_APPLY for g in evalset.grades.values())
    common: dict[str, Any] = {
        "model": options.model,
        "prompt_hash": version,
        "effective_profile_hash": effective_hash,
        "repeat": options.repeat,
        "labelled": len(evalset.jobs),
        "relevant": relevant,
        "rejected_labelled": evalset.rejected_labelled,
        "rejected_would_apply": evalset.rejected_would_apply,
        "cost_usd": _cost(ledger),
    }

    if options.noise_check:
        floor = noise_floor(results[0], results[1])
        report.lines += [
            "noise check: the same eval twice, nothing changed",
            *noise_table(results[0], results[1], floor),
        ]
        if options.save:
            report.saved_id = store.save_result(session, kind=NOISE, metrics=floor, **common)
            report.lines.append(
                f"saved as noise check {report.saved_id}: "
                f"marks changes for {options.model} with --repeat {options.repeat}"
            )
    else:
        now = results[0]
        stored, unstored = stored_metrics(session, evalset, effective_hash)
        last = store.last_result(session, EVAL)
        noise = store.last_result(session, NOISE, model=options.model, repeat=options.repeat)
        if last is not None:
            report.lines.append(
                f"last: eval {last.id} ({last.created_at:%Y-%m-%d}), model {last.model}, "
                f"prompt {last.prompt_hash}, repeat {last.repeat}, {last.labelled} labelled"
            )
        report.lines += eval_table(
            now, stored, last.metrics if last else None, noise.metrics if noise else None
        )
        if unstored:
            report.lines.append(f"stored: {unstored} jobs have no stored LLM score (ranked last)")
        report.lines.append(
            f"noise floor: noise check {noise.id}"
            if noise
            else "noise floor: none yet for this model and --repeat (run with --noise-check)"
        )
        if options.save:
            report.saved_id = store.save_result(session, kind=EVAL, metrics=now, **common)
            report.lines.append(f"saved as eval {report.saved_id}")
    report.lines.append(filter_line(evalset))
    report.lines.append(cost_text(ledger, fallbacks))
    if fallbacks:
        report.lines.append("warning: some jobs got the rule score, not the LLM's: the metrics are not clean")
    session.commit()
    return report


# --- CLI -----------------------------------------------------------------------------------------


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="evals.run_eval", description="Re-rank labelled jobs; print metrics."
    )
    parser.add_argument("--repeat", type=int, default=1, help="rank each job N times; average the scores")
    parser.add_argument("--noise-check", action="store_true", help="run the eval twice; save the difference")
    parser.add_argument("--no-save", action="store_true", help="print only; save nothing to eval_result")
    parser.add_argument("--model", help="rank with this model instead of RANK_MODEL")
    args = parser.parse_args(argv)
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")
    return args


async def _main(args: argparse.Namespace, session: Session, settings: Settings) -> EvalReport:
    async with PoliteClient() as http:
        await ensure_encoding_file(http)
        stored = await current_profile(session, settings, http)
    client = AsyncOpenAI(api_key=settings.require("openai_api_key"))
    try:
        return await run_eval(
            session,
            client=client,
            registry=companies(),
            profile=stored.profile,
            effective_hash=stored.effective_hash,
            tokenizer=load_tokenizer(),
            options=EvalOptions(
                model=args.model or settings.require("rank_model"),
                repeat=args.repeat,
                noise_check=args.noise_check,
                save=not args.no_save,
                token_budget=settings.rank_token_budget or rank.DEFAULT_TOKEN_BUDGET,
            ),
        )
    finally:
        await client.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    settings = Settings()
    engine = make_engine(settings.require("database_url"))
    try:
        with Session(engine) as session:
            report = asyncio.run(_main(args, session, settings))
    except EvalError as exc:
        print(f"evals.run_eval: {exc}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    print("\n".join(report.lines))
    return report.code


if __name__ == "__main__":
    raise SystemExit(main())
