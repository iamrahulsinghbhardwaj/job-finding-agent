"""Take-your-shot suggestions by hand (HLD §6, Brick 28). Reads only.

    python -m jobagent.jobs.suggest --show        # today's suggestions with their score parts
    python -m jobagent.jobs.suggest --estimate    # per-day token and cost estimate for the LLM step

The twice-daily run (jobs.run) computes the suggestions on its first run of the day (IST) and
reuses them on the second. --show prints each one's name, score parts, fit, why_you and angle
locally; under CI (public logs) only counts. --estimate prices today's shortlist as if every company
went to the LLM (the worst case, no cache), using the stored profile, the last run's effective
profile hash, the local tiktoken table (.cache/tiktoken, written by any ranking run) and RANK_MODEL.
"""

import argparse
import sys
from collections.abc import Sequence

from sqlalchemy.orm import Session

from jobagent.core.ci import in_ci
from jobagent.core.clock import now_utc
from jobagent.core.settings import Settings
from jobagent.core.tokens import TokenizerError, load_tokenizer
from jobagent.db import suggest as store
from jobagent.db.session import make_engine
from jobagent.db.suggest import TodaySuggestion
from jobagent.pipeline.profile import get_profile
from jobagent.pipeline.suggest import IST, PICKS, day_start, estimate_day


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="jobagent.jobs.suggest", description="Take-your-shot suggestions.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--show", action="store_true", help="today's suggestions")
    mode.add_argument("--estimate", action="store_true", help="per-day token and cost estimate")
    return parser.parse_args(argv)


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


def _show(session: Session) -> str:
    now = now_utc()
    rows = store.suggestions_since(session, day_start(now))
    return format_show(rows, now.astimezone(IST).date().isoformat(), with_names=not in_ci())


def _estimate(session: Session, settings: Settings) -> tuple[str, int]:
    if settings.rank_model is None:
        return "RANK_MODEL is not set: put it in .env (see .env.example).", 2
    stored = get_profile(session)
    effective = store.latest_effective_hash(session)
    if stored is None or effective is None:
        return "No stored profile or ranking yet: run jobagent.jobs.run first.", 1
    try:
        tokenizer = load_tokenizer()
    except TokenizerError as exc:
        return f"Tokenizer unavailable ({exc}): run jobagent.jobs.run once to cache it.", 1
    model = settings.require("rank_model")
    estimate = estimate_day(session, stored.profile, effective, tokenizer, model=model, now=now_utc())
    return estimate.summary(model), 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    settings = Settings()
    if settings.database_url is None:
        print("DATABASE_URL is not set: put it in .env (see .env.example).", file=sys.stderr)
        return 2
    engine = make_engine(settings.require("database_url"))
    try:
        with Session(engine) as session:
            if args.show:
                print(_show(session))
                return 0
            text, code = _estimate(session, settings)
    finally:
        engine.dispose()
    print(text, file=sys.stderr if code else sys.stdout)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
