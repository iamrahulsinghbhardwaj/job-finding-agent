"""Take-your-shot suggestions by hand (HLD §6, Brick 28).

    python -m jobagent.jobs.suggest --show                      # today's suggestions
    python -m jobagent.jobs.suggest --preview                   # the top 10 now; writes nothing
    python -m jobagent.jobs.suggest --estimate                  # tokens and cost of the missing fits
    python -m jobagent.jobs.suggest --score-all --dry-run       # how many need a fit, and the cost
    python -m jobagent.jobs.suggest --score-all [--max-tokens N]   # one-off: fill the fit cache
    python -m jobagent.jobs.suggest --clear-unshown --dry-run   # how many suggestions would go
    python -m jobagent.jobs.suggest --clear-unshown             # remove them

--show and --preview print names, score parts, why_you and angle locally; under CI (public logs)
only counts. --preview, --estimate and --score-all use the stored profile with your overrides file
(PROFILE_OVERRIDES_SAS_URL), exactly as the twice-daily run resolves it, so their profile hash is
the run's. --score-all calls the LLM (OPENAI_API_KEY, RANK_MODEL) for every candidate without a
valid cached fit, within its own token cap (not the daily SUGGEST_TOKEN_BUDGET), committing every
50 companies; it refuses to run before migration 0016. --clear-unshown removes "suggested" rows
the suggester made that nothing touched and no digest showed; cached fits stay.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence

from openai import AsyncOpenAI
from sqlalchemy.orm import Session

from jobagent.core.ci import in_ci
from jobagent.core.clock import now_utc
from jobagent.core.http import PoliteClient
from jobagent.core.llm import LlmLedger
from jobagent.core.settings import Settings
from jobagent.core.tokens import Tokenizer, ensure_encoding_file, load_tokenizer
from jobagent.db import suggest as store
from jobagent.db.session import make_engine
from jobagent.db.suggest import TodaySuggestion
from jobagent.pipeline import suggest
from jobagent.pipeline.profile import ProfileSync, get_profile, load_overrides
from jobagent.pipeline.suggest import IST, PICKS, Preview, day_start

OPTIONS = {"reasoning_effort": "low"}  # as the twice-daily run (jobs/run.RANK_OPTIONS)
NEEDS_0016 = "company_fit.prompt_hash is missing: apply migration 0016 first (the next run does)."


class CliError(Exception):
    """A setup problem: printed to stderr with exit code 1 or 2."""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="jobagent.jobs.suggest", description="Take-your-shot suggestions.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--show", action="store_true", help="today's suggestions")
    mode.add_argument(
        "--preview", action="store_true", help="the top 10 now, from cached fits; writes nothing"
    )
    mode.add_argument("--estimate", action="store_true", help="tokens and cost of the missing fits")
    mode.add_argument("--score-all", action="store_true", help="one-off: score every candidate without a fit")
    mode.add_argument(
        "--clear-unshown", action="store_true", help="remove untouched, never-shown suggestions"
    )
    parser.add_argument("--dry-run", action="store_true", help="--score-all / --clear-unshown: count only")
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=suggest.DEFAULT_SCORE_ALL_TOKENS,
        help=f"--score-all token cap (default {suggest.DEFAULT_SCORE_ALL_TOKENS:,})",
    )
    args = parser.parse_args(argv)
    if args.dry_run and not (args.score_all or args.clear_unshown):
        parser.error("--dry-run goes with --score-all or --clear-unshown")
    if args.max_tokens <= 0:
        parser.error("--max-tokens must be > 0")
    return args


# --- output --------------------------------------------------------------------------------------


def format_show(rows: Sequence[TodaySuggestion], day: str, *, with_names: bool) -> str:
    """Name, score parts, why_you and angle locally; counts only under CI."""
    statuses = ", ".join(f"{s} {sum(r.status == s for r in rows)}" for s in sorted({r.status for r in rows}))
    head = f"suggestions for {day} (IST): {len(rows)} of {PICKS}" + (f" ({statuses})" if rows else "")
    if not with_names:
        return head
    lines = [head]
    for i, r in enumerate(rows, start=1):
        s = r.score
        lines.append(
            f"  {i}. {r.company_name} ({r.company_slug}) [{r.niche or 'no niche'}] {r.status}: "
            f"final {s.get('final')} = fit {s.get('fit')} | signal {s.get('signal')} stage {s.get('stage')} "
            f"openness {s.get('openness')} roles {s.get('roles')}"
        )
        lines.append(f"     why you: {s.get('why_you')}")
        lines.append(f"     angle:   {s.get('angle')}")
    return "\n".join(lines)


def format_preview(result: Preview, *, with_names: bool) -> str:
    """The top 10 with parts, why_you and angle locally; counts only under CI."""
    head = (
        f"preview: top {len(result.top)} of {result.with_fit} candidates with a valid fit "
        f"({result.candidates} candidates, {result.excluded_no_sponsorship} excluded: no sponsorship); "
        "nothing written"
    )
    if not with_names:
        return head
    lines = [head]
    for i, c in enumerate(result.top, start=1):
        p, company = c.item.parts, c.item.company
        lines.append(
            f"{i:>2}. {company.name} ({company.slug}) [{company.niche or 'no niche'}] final {c.final} = "
            f"fit {c.fit.fit} | signal {p.signal} stage {p.stage} openness {p.openness} roles {p.roles}"
        )
        lines.append(f"     why you: {c.fit.why_you}")
        lines.append(f"     angle:   {c.fit.angle}")
    return "\n".join(lines)


def format_clear(count: int, *, dry_run: bool) -> str:
    if dry_run:
        return f"clear-unshown (dry run): {count} untouched, never-shown suggestions would be removed"
    return f"clear-unshown: removed {count} untouched, never-shown suggestions"


# --- modes ---------------------------------------------------------------------------------------


async def resolved_profile(session: Session, settings: Settings, http: PoliteClient) -> ProfileSync:
    """The stored profile with the overrides file, as the twice-daily run resolves it (no LLM call)."""
    url = settings.profile_overrides_sas_url
    overrides = await load_overrides(http, url.get_secret_value()) if url else None
    stored = get_profile(session, overrides=overrides)
    if stored is None:
        raise CliError("No stored profile yet: run jobagent.jobs.run first.")
    weights = overrides.suggestion_weights if overrides else None
    return ProfileSync(
        stored.version, False, None, stored.profile, stored.overridden, stored.effective_hash, weights
    )


async def _tokenizer(http: PoliteClient) -> Tokenizer:
    await ensure_encoding_file(http)
    return load_tokenizer()


def _require_0016(session: Session) -> None:
    if not store.has_prompt_hash(session):
        raise CliError(NEEDS_0016)


def _model(settings: Settings) -> str:
    if settings.rank_model is None:
        raise CliError("RANK_MODEL is not set: put it in .env (see .env.example).", 2)
    return settings.require("rank_model")


async def _preview(session: Session, settings: Settings) -> str:
    _require_0016(session)
    async with PoliteClient() as http:
        profile = await resolved_profile(session, settings, http)
    weights = suggest.weights_from(profile.suggestion_weights)
    result = suggest.preview(session, effective_hash=profile.effective_hash, weights=weights, now=now_utc())
    session.rollback()  # read only
    return format_preview(result, with_names=not in_ci())


async def _estimate(session: Session, settings: Settings) -> str:
    _require_0016(session)
    model = _model(settings)
    async with PoliteClient() as http:
        profile = await resolved_profile(session, settings, http)
        tokenizer = await _tokenizer(http)
    result = suggest.estimate(session, profile, tokenizer, model=model, now=now_utc())
    session.rollback()
    return result.summary(model)


async def _score_all(session: Session, settings: Settings, *, dry_run: bool, max_tokens: int) -> str:
    _require_0016(session)
    model = _model(settings)
    async with PoliteClient() as http:
        profile = await resolved_profile(session, settings, http)
        tokenizer = await _tokenizer(http)
    if dry_run:
        result = suggest.estimate(session, profile, tokenizer, model=model, now=now_utc())
        session.rollback()
        return f"score-all (dry run, token cap {max_tokens:,}): {result.summary(model)}"
    if settings.openai_api_key is None:
        raise CliError("OPENAI_API_KEY is not set: put it in .env (see .env.example).", 2)
    client = AsyncOpenAI(api_key=settings.require("openai_api_key"))
    try:
        report = await suggest.score_all(
            session,
            client=client,
            profile=profile,
            model=model,
            tokenizer=tokenizer,
            max_tokens=max_tokens,
            ledger=LlmLedger(),
            now=now_utc(),
            commit=session.commit,
            options=OPTIONS,
        )
    finally:
        await client.close()
    session.commit()
    return report.summary()


def _clear(session: Session, *, dry_run: bool) -> str:
    ids = store.unshown_suggestions(session)
    if dry_run:
        session.rollback()
        return format_clear(len(ids), dry_run=True)
    removed = store.delete_outreach(session, ids)
    session.commit()
    return format_clear(removed, dry_run=False)


def _show(session: Session) -> str:
    now = now_utc()
    rows = store.suggestions_since(session, day_start(now))
    return format_show(rows, now.astimezone(IST).date().isoformat(), with_names=not in_ci())


def run_mode(session: Session, settings: Settings, args: argparse.Namespace) -> str:
    if args.show:
        return _show(session)
    if args.clear_unshown:
        return _clear(session, dry_run=args.dry_run)
    if args.preview:
        return asyncio.run(_preview(session, settings))
    if args.estimate:
        return asyncio.run(_estimate(session, settings))
    return asyncio.run(_score_all(session, settings, dry_run=args.dry_run, max_tokens=args.max_tokens))


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    settings = Settings()
    if settings.database_url is None:
        print("DATABASE_URL is not set: put it in .env (see .env.example).", file=sys.stderr)
        return 2
    engine = make_engine(settings.require("database_url"))
    try:
        with Session(engine) as session:
            print(run_mode(session, settings, args))
    except CliError as exc:
        print(str(exc), file=sys.stderr)
        return exc.code
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
