"""Label ranked jobs by hand for the ranking evals.

    uv run python -m evals.label                       # 30 cards
    uv run python -m evals.label --limit 50 --include-rejected 20 --show-reason

Each card shows a job's title, company, location, years and the start of its requirements section
(about 400 characters of the saved description). Blind by default: no score, no fit and no
reason, so the model's view cannot steer the label; --show-reason adds the reason back.

Cards come from two pools, both shuffled the same way and shown the same way:
- ranked: jobs the LLM ranked for the current profile, spread evenly over High, Medium and Low
  (Low never reaches the email; without it, recall would only ever see the model's own top picks);
- rejected (--include-rejected PCT, default 10): jobs the rule filter dropped, spread over the
  rejection reasons. run_eval reports how many of them you would have applied to.
A job with no saved description (filter-rejected jobs never keep one) has its posting fetched
once, politely, and not saved.

Keys (then Enter): 2 = would apply, 1 = maybe, 0 = no, o = open the link, s = skip, u = undo,
q = quit. Every label is committed at once (eval_label; latest label wins), so quitting loses
nothing. Run it locally only: it prints job details, which public CI logs must never carry.
"""

import argparse
import asyncio
import random
import re
import sys
import textwrap
import webbrowser
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy.orm import Session

from evals import store
from evals.common import EvalError, companies, current_profile
from evals.store import RANKED, REJECTED, Key, StoredJob
from jobagent.adapters import build_source
from jobagent.core.contracts import JobSource
from jobagent.core.http import PoliteClient
from jobagent.core.models import Company, SourceStatus
from jobagent.core.settings import Settings
from jobagent.db.session import make_engine
from jobagent.jobs.run import in_ci
from jobagent.pipeline.filter import passes

CARD_LIMIT = 30
REJECTED_PCT = 10
SEED = 19
REQUIREMENTS_CHARS = 400
WIDTH = 100
LABELS = {"2": "would apply", "1": "maybe", "0": "no"}
PROMPT = "label [2 apply / 1 maybe / 0 no / o open / s skip / u undo / q quit]: "

# Section headings, most specific first: the first one found anywhere in the posting wins.
_HEADINGS = (
    r"basic qualifications",
    r"minimum qualifications",
    r"required qualifications",
    r"requirements",
    r"qualifications",
    "what you['\u2019]?ll need",
    r"what you will need",
    "what we['\u2019]?re looking for",
    r"who you are",
    r"you should have",
    r"you have",
    r"about you",
    r"must haves?",
)
_BULLET = re.compile("^[\\s\\-\u2022*\u00b7\u2013\u2014]+")


@dataclass(frozen=True)
class Card:
    stored: StoredJob
    shown_as: str  # RANKED or REJECTED: stored with the label, never shown
    company_name: str
    reason: str | None  # the ranker's reason (ranked cards only); shown only with --show-reason
    group: str  # fit (ranked) or rejection reason (rejected): to spread the picks, never shown

    @property
    def key(self) -> Key:
        return self.stored.key


# --- cards ---------------------------------------------------------------------------------------


def requirements_excerpt(text: str, limit: int = REQUIREMENTS_CHARS) -> str | None:
    """About `limit` characters from the requirements section, bullets joined with "; ". Falls back
    to the start of the posting (marked so) when no heading is found; None for an empty posting."""
    if not text.strip():
        return None
    for heading in _HEADINGS:
        match = re.search(rf"(?im)^[^\w\n]*{heading}\b[^\n]{{0,40}}$", text)
        if match:
            body = _joined(text[match.end() :])
            if body:
                return _cut(body, limit)
    return "(start of posting) " + _cut(_joined(text), limit)


def _joined(text: str) -> str:
    lines = (_BULLET.sub("", line).strip() for line in text.splitlines())
    return "; ".join(" ".join(line.split()) for line in lines if line)


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ;,") + " …"


def years_text(min_yoe: int | None, max_yoe: int | None) -> str:
    if min_yoe is None:
        return "years not stated"
    if max_yoe is not None and max_yoe != min_yoe:
        return f"{min_yoe}\u2013{max_yoe} years"
    return f"{min_yoe}+ years"


def render_card(card: Card, number: int, total: int, requirements: str | None, *, show_reason: bool) -> str:
    """The card as printed. Nothing on it tells a ranked card from a rejected one, unless
    --show-reason (rejected jobs have no reason)."""
    job = card.stored.job
    indent = " " * 7
    lines = [
        f"\n[{number}/{total}] {job.title}",
        f"{indent}{card.company_name} · {job.location_raw or 'location not stated'} · "
        f"{years_text(job.min_yoe, job.max_yoe)}",
        textwrap.fill(
            f"requirements: {requirements or 'not available'}",
            WIDTH,
            initial_indent=indent,
            subsequent_indent=indent + "  ",
        ),
    ]
    if show_reason:
        reason = card.reason or "(not ranked: the filter rejected it)"
        lines.append(
            textwrap.fill(f"reason: {reason}", WIDTH, initial_indent=indent, subsequent_indent=indent)
        )
    lines.append(f"{indent}{job.url}")
    return "\n".join(lines)


def pick_cards(
    ranked: Sequence[Card], rejected: Sequence[Card], *, limit: int, rejected_pct: int, rng: random.Random
) -> list[Card]:
    """`rejected_pct` percent of `limit` from the rejected pool (as many as there are), the rest
    from the ranked pool; each pool spread evenly over its groups; then all shuffled together."""
    n_rejected = min(len(rejected), round(limit * rejected_pct / 100))
    n_ranked = min(len(ranked), limit - n_rejected)
    picked = _spread(ranked, n_ranked, rng) + _spread(rejected, n_rejected, rng)
    rng.shuffle(picked)
    return picked


def _spread(cards: Sequence[Card], n: int, rng: random.Random) -> list[Card]:
    groups: dict[str, list[Card]] = defaultdict(list)
    for card in cards:
        groups[card.group].append(card)
    for name in sorted(groups):
        rng.shuffle(groups[name])
    order = sorted(groups)
    picked: list[Card] = []
    while len(picked) < n:
        for name in order:
            if groups[name] and len(picked) < n:
                picked.append(groups[name].pop())
    return picked


def build_pools(
    ranked: Sequence[store.RankedJob],
    unranked: Sequence[StoredJob],
    registry: Mapping[str, Company],
    labelled: set[Key],
) -> tuple[list[Card], list[Card]]:
    """Unlabelled cards: ranked jobs, and unranked jobs the current filter rejects."""
    ranked_cards = [
        Card(r.stored, RANKED, registry[slug].name, r.reason, r.fit)
        for r in ranked
        if (slug := r.stored.job.company_slug) in registry and r.stored.key not in labelled
    ]
    rejected_cards: list[Card] = []
    for stored in unranked:
        company = registry.get(stored.job.company_slug)
        if company is None or stored.key in labelled:
            continue
        ok, reason = passes(stored.job, company)
        if not ok:
            rejected_cards.append(Card(stored, REJECTED, company.name, None, reason))
    return ranked_cards, rejected_cards


# --- descriptions --------------------------------------------------------------------------------


class Postings:
    """A card's description: the saved one, else the posting fetched once through the job's own
    source (never saved). "" when there is none or the fetch fails."""

    def __init__(self, http: PoliteClient | None, registry: Mapping[str, Company]) -> None:
        self._http = http
        self._registry = registry
        self._sources: dict[tuple[str, str, str], JobSource | None] = {}
        self._texts: dict[Key, str] = {}

    async def text(self, stored: StoredJob) -> str:
        if stored.job.description_text:
            return stored.job.description_text
        if stored.key not in self._texts:
            self._texts[stored.key] = await self._fetch(stored)
        return self._texts[stored.key]

    async def _fetch(self, stored: StoredJob) -> str:
        source = self._source(stored)
        if source is None:
            return ""
        try:
            detail = await source.get_details(stored.job.source_job_id)
        except Exception:  # one posting must never stop labelling
            return ""
        return detail.description_text

    def _source(self, stored: StoredJob) -> JobSource | None:
        ref = (stored.job.company_slug, stored.platform, stored.tenant)
        if ref not in self._sources:
            self._sources[ref] = None
            company = self._registry.get(stored.job.company_slug)
            if company is not None and self._http is not None:
                for config in company.sources:
                    if (
                        config.platform.value == stored.platform
                        and config.tenant == stored.tenant
                        and config.status is SourceStatus.ACTIVE
                    ):
                        self._sources[ref] = build_source(company, config, self._http)
        return self._sources[ref]


# --- the labelling loop --------------------------------------------------------------------------


@dataclass(frozen=True)
class LabelSummary:
    saved: Counter[int]  # label -> count, labels kept from this session (undone ones removed)
    skipped: int
    quit: bool


async def label_cards(
    session: Session,
    cards: Sequence[Card],
    *,
    postings: Postings,
    ask: Callable[[str], str],
    say: Callable[[str], None],
    open_url: Callable[[str], object],
    show_reason: bool = False,
) -> LabelSummary:
    saved: dict[Key, int] = {}
    history: list[tuple[int, Key, tuple[int, str] | None]] = []  # (card index, key, earlier label)
    skipped = 0
    i = 0
    while i < len(cards):
        card = cards[i]
        text = await postings.text(card.stored)
        say(render_card(card, i + 1, len(cards), requirements_excerpt(text), show_reason=show_reason))
        while True:
            try:
                answer = ask(PROMPT).strip().lower()
            except EOFError:
                answer = "q"
            if answer in LABELS:
                previous = store.save_label(session, card.key, int(answer), card.shown_as)
                session.commit()
                history.append((i, card.key, previous))
                saved[card.key] = int(answer)
                i += 1
                break
            if answer == "s":
                skipped += 1
                i += 1
                break
            if answer == "o":
                open_url(str(card.stored.job.url))
                continue
            if answer == "u":
                if not history:
                    say("nothing to undo")
                    continue
                i, key, previous = history.pop()
                store.restore_label(session, key, previous)
                session.commit()
                saved.pop(key, None)
                say("undone: showing that card again")
                break
            if answer == "q":
                return LabelSummary(Counter(saved.values()), skipped, quit=True)
            say("type 2, 1, 0, o, s, u or q")
    return LabelSummary(Counter(saved.values()), skipped, quit=False)


def format_summary(summary: LabelSummary, total_labels: int) -> str:
    """Counts only."""
    n = sum(summary.saved.values())
    parts = ", ".join(f"{summary.saved[int(k)]} {name}" for k, name in LABELS.items())
    return f"saved {n} labels ({parts}), skipped {summary.skipped}; {total_labels} labels in total"


# --- CLI -----------------------------------------------------------------------------------------


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="evals.label", description="Label ranked jobs for the evals.")
    parser.add_argument(
        "--limit", type=int, default=CARD_LIMIT, help=f"cards this session (default {CARD_LIMIT})"
    )
    parser.add_argument(
        "--include-rejected",
        type=int,
        default=REJECTED_PCT,
        metavar="PCT",
        help=f"percent of cards from filter-rejected jobs (default {REJECTED_PCT})",
    )
    parser.add_argument("--show-reason", action="store_true", help="show the ranker's reason on each card")
    parser.add_argument("--seed", type=int, default=SEED, help="shuffle seed")
    args = parser.parse_args(argv)
    if args.limit < 1:
        parser.error("--limit must be at least 1")
    if not 0 <= args.include_rejected <= 100:
        parser.error("--include-rejected must be between 0 and 100")
    return args


async def _label(args: argparse.Namespace, session: Session, settings: Settings) -> int:
    registry = companies()
    async with PoliteClient() as http:
        profile = await current_profile(session, settings, http)
        labelled = set(store.labels(session))
        ranked, rejected = build_pools(
            store.ranked_pool(session, profile.effective_hash),
            store.unranked_jobs(session, profile.effective_hash),
            registry,
            labelled,
        )
        rng = random.Random(args.seed)
        cards = pick_cards(ranked, rejected, limit=args.limit, rejected_pct=args.include_rejected, rng=rng)
        print(
            f"{len(cards)} cards (pools: {len(ranked)} ranked, {len(rejected)} filter-rejected, "
            f"{len(labelled)} already labelled). Score, fit"
            + (" are hidden." if args.show_reason else " and reason are hidden.")
        )
        if not cards:
            print("nothing left to label")
            return 0
        summary = await label_cards(
            session,
            cards,
            postings=Postings(http, registry),
            ask=input,
            say=print,
            open_url=webbrowser.open,
            show_reason=args.show_reason,
        )
    print("\n" + format_summary(summary, len(store.labels(session))))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if in_ci():
        print("evals.label is interactive and prints job details: run it locally, not in CI", file=sys.stderr)
        return 2
    settings = Settings()
    engine = make_engine(settings.require("database_url"))
    try:
        with Session(engine) as session:
            return asyncio.run(_label(args, session, settings))
    except EvalError as exc:
        print(f"evals.label: {exc}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
