"""Does the suggester's fit rubric generalize? 3 invented profiles x the same 16 invented companies.

    uv run python -m evals.suggest_generality --estimate         # calls, tokens and cost; no LLM
    uv run python -m evals.suggest_generality                    # old and new rubric, one run each
    uv run python -m evals.suggest_generality --repeat 3         # each pair's fit averaged over 3 calls
    uv run python -m evals.suggest_generality --rubric new       # one rubric only (no verdict)

Company 16's only role is data-platform work (expected plausible or strong for the backend profile).
Companies 13-15 test the open-roles rule for the backend profile: no roles listed (no penalty),
backend roles in another language (a small deduction), only roles in other disciplines (weak).

Every pair has an expected band (strong 75+, plausible 50-74, weak below 50). Each rubric scores
all 48 pairs with the real prompt layout (rubric, profile JSON, company block) and options; the
report gives, per profile and overall: band accuracy, score spread (standard deviation and range)
and separation (mean fit of the expected-strong pairs minus the expected-weak ones).

Rubrics:
- old: the rubric on main before fix-suggest-scoring (frozen in suggest_rubric_main.txt), with its
  company block (a "Recent signals" section, empty here: the companies are invented);
- new: pipeline/suggest.RUBRIC with today's company block.

Known limit: the new rubric is too generous for the ML/data profile on backend-only roles (7/12 vs
10/12 for the old rubric on the original 12); likely needs a discipline check in code (TODO v2).

Everything here is invented (no CV, no real candidate), so printing it is safe; it still refuses to
run in CI, like the other local eval tools, and never touches the database.
"""

import argparse
import asyncio
import json
import statistics
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from openai import AsyncOpenAI
from openai.types.chat import ChatCompletionMessageParam

from jobagent.core import llm
from jobagent.core.ci import refuse_in_ci
from jobagent.core.http import PoliteClient
from jobagent.core.settings import Settings
from jobagent.core.tokens import Tokenizer, count, ensure_encoding_file, load_tokenizer
from jobagent.db.suggest import CandidateCompany
from jobagent.pipeline import suggest
from jobagent.pipeline.profile_schema import CandidateProfile, Role
from jobagent.pipeline.rank import CACHE_MIN_TOKENS, TokenBudget, profile_message, prompt_tokens

Band = Literal["strong", "plausible", "weak"]
BANDS: tuple[Band, ...] = ("strong", "plausible", "weak")
Want = Literal["strong", "plausible", "weak", "plausible+"]  # plausible+: plausible or strong
RubricName = Literal["old", "new"]
BOTH: tuple[RubricName, ...] = ("old", "new")

OLD_RUBRIC = (Path(__file__).with_name("suggest_rubric_main.txt")).read_text().rstrip("\n")
OPTIONS = {"reasoning_effort": "low"}
DESCRIPTION = "Old vs new suggester rubric on 3 invented profiles x 16 invented companies."
DEFAULT_MAX_TOKENS = 600_000  # all calls together; each call reserves its prompt + MAX_OUTPUT_TOKENS
OUT = Path(__file__).resolve().parents[1] / "out"  # gitignored: suggest_generality_<rubrics>.json


# --- the invented data -------------------------------------------------------------------------


def _role(title: str, company: str, start: str, end: str | None) -> Role:
    return Role(title=title, company=company, start=start, end=end, is_internship=False)


PROFILES: dict[str, CandidateProfile] = {
    # A distributed-systems backend engineer; one payments job, not a payments specialist.
    "backend": CandidateProfile(
        years_experience=6.5,
        seniority="senior",
        primary_stack=["Go", "Java", "Kafka", "PostgreSQL", "Kubernetes"],
        secondary_skills=["Redis", "gRPC", "Terraform", "Python"],
        domains=["ad tech", "logistics", "payments"],
        notable_projects=[
            "Built an event ingestion pipeline handling 2 million events per second for real-time ad bidding",
            "Designed a multi-region job scheduler on Kubernetes used by 30 services",
            "Wrote a payout reconciliation service during one year at a payments startup",
        ],
        target_titles=["Senior Backend Engineer", "Distributed Systems Engineer"],
        roles=[
            _role("Senior Backend Engineer", "Northwind Ads", "2021-03", None),
            _role("Backend Engineer", "Contoso Freight", "2019-01", "2021-02"),
            _role("Software Engineer", "Fabrikam Pay", "2018-01", "2018-12"),
        ],
    ),
    "frontend": CandidateProfile(
        years_experience=5.2,
        seniority="senior",
        primary_stack=["TypeScript", "React", "CSS", "Storybook"],
        secondary_skills=["Next.js", "Figma", "Playwright", "Node.js"],
        domains=["e-commerce", "developer tools"],
        notable_projects=[
            "Built a design system of 120 React components used by 40 product teams",
            "Created accessibility audit tooling that runs in every pull request",
            "Cut checkout page load time by 45% through bundle splitting",
        ],
        target_titles=["Senior Frontend Engineer", "Design Systems Engineer"],
        roles=[
            _role("Senior Frontend Engineer", "Tailspin Shop", "2022-01", None),
            _role("Frontend Engineer", "Litware Dev", "2019-10", "2021-12"),
        ],
    ),
    "ml": CandidateProfile(
        years_experience=4.1,
        seniority="mid",
        primary_stack=["Python", "PyTorch", "Spark", "Airflow", "SQL"],
        secondary_skills=["Docker", "MLflow", "scikit-learn", "Kubernetes"],
        domains=["healthcare", "retail forecasting"],
        notable_projects=[
            "Built a demand-forecasting pipeline for 2,000 stores on Spark and Airflow",
            "Ran a feature store serving 300 features to online models",
            "Trained and served a medical image classifier behind a low-latency API",
        ],
        target_titles=["ML Engineer", "Data Engineer"],
        roles=[
            _role("ML Engineer", "Adatum Health", "2022-06", None),
            _role("Data Engineer", "Wingtip Retail", "2020-11", "2022-05"),
        ],
    ),
}


@dataclass(frozen=True)
class EvalCompany:
    key: str
    finance: bool
    company: CandidateCompany
    roles: tuple[str, ...]


def _company(
    number: int, key: str, name: str, niche: str, one_liner: str, size: int, *roles: str
) -> EvalCompany:
    company = CandidateCompany(
        id=number,
        slug=key,
        name=name,
        niche=niche,
        one_liner=one_liner,
        team_size=size,
        yc_batch=None,
        regions=(),
    )
    return EvalCompany(key, niche == "Fintech", company, roles)


COMPANIES: tuple[EvalCompany, ...] = (
    _company(
        1, "bus-telemetry", "Voltline", "Mobility", "Real-time telemetry for electric bus fleets", 18,
        "Senior Backend Engineer (Go, Kafka)",
    ),
    _company(
        2, "marketplace-sync", "Shelfsync", "E-commerce integrations",
        "One API to sync inventory across 40 online marketplaces", 25,
        "Backend Engineer (Java)", "Integrations Engineer",
    ),
    _company(
        3, "webhooks", "Hookrelay", "Developer tools",
        "Webhook and event delivery infrastructure for SaaS developers", 12,
        "Senior Distributed Systems Engineer (Go)",
    ),
    _company(
        4, "valuation-addin", "Modelcell", "Fintech",
        "Excel add-in for equity research analysts to build valuation models", 15,
        "Quantitative Developer (C#, Excel VBA)",
    ),
    _company(
        5, "visual-testing", "Pixelproof", "Developer tools",
        "Component library and visual regression testing for product teams", 10,
        "Senior Frontend Engineer (React, TypeScript)",
    ),
    _company(
        6, "checkout-widgets", "Tillkit", "E-commerce", "Accessible checkout widgets for online stores", 20,
        "Senior Frontend Engineer (React)", "Design Systems Engineer",
    ),
    _company(
        7, "dashboard-builder", "Panelwise", "Productivity",
        "No-code dashboard builder for operations teams", 22,
        "Frontend Engineer (React, TypeScript, data visualization)",
        "Full-stack Engineer (TypeScript, Node.js)",
    ),
    _company(
        8, "grocery-forecasting", "Cartcast", "Retail AI", "Demand forecasting for grocery chains", 16,
        "ML Engineer (Python, PyTorch)", "Data Engineer (Spark, Airflow)",
    ),
    _company(
        9, "gpu-serving", "Servewell", "ML infrastructure",
        "Model serving and GPU autoscaling for AI teams", 14,
        "Senior Backend Engineer (Go, Kubernetes)", "ML Platform Engineer (Python)",
    ),
    _company(
        10, "radiology-triage", "Scanlane", "Healthcare AI",
        "Radiology report triage with computer vision", 28,
        "ML Engineer (PyTorch, medical imaging)",
    ),
    _company(
        11, "card-fraud", "Graphguard", "Fintech",
        "Fraud detection for card issuers using transaction graphs", 35,
        "ML Engineer (Python, graph models)", "Data Engineer (Spark, Kafka)",
    ),
    _company(
        12, "restaurant-sites", "Menuforge", "Restaurant tech",
        "Website builder for independent restaurants", 9,
        "Full-stack Engineer (TypeScript, React, Node.js)",
    ),
    # Role cases for the backend profile (Go, Java): no roles; same discipline, another language;
    # only other disciplines.
    _company(
        13, "sensor-replay", "Replaybay", "Industrial IoT",
        "Event ingestion and replay for industrial sensor fleets", 8,
    ),
    _company(
        14, "delivery-order-sync", "Ordermesh", "Restaurant tech",
        "High-volume order sync between restaurants and delivery apps", 20,
        "Senior Backend Engineer (Elixir)", "Backend Engineer (Ruby on Rails)",
    ),
    _company(
        15, "freight-matching", "Loadlink", "Logistics",
        "Load matching and carrier integrations for freight brokers", 40,
        "Senior iOS Engineer (Swift)", "Account Executive",
    ),
    # A data-platform role only: the same discipline for a backend engineer who built event pipelines.
    _company(
        16, "clinic-data-platform", "Tallyway", "Healthcare data",
        "Streaming data platform for clinic scheduling and billing events", 24,
        "Data Platform Engineer (Python, streaming pipelines)",
    ),
)  # fmt: skip

S, P, W, PS = "strong", "plausible", "weak", "plausible+"
# Expected band per profile, in COMPANIES order. Judgment calls: edit them here if you disagree.
_EXPECTED_ROWS: dict[str, tuple[Want, ...]] = {
    #           bus  sync web  xls  vis  chk  dash groc gpu  rad  frd  site  rply ordr frgt dplt
    "backend":  (S,   S,   S,   W,   W,   W,   P,   P,   S,   W,   P,   W,    S,   S,   W,   PS),
    "frontend": (W,   W,   W,   W,   S,   S,   S,   W,   W,   W,   W,   P,    W,   W,   W,   W),
    "ml":       (W,   W,   W,   W,   W,   W,   W,   S,   S,   S,   P,   W,    W,   W,   W,   PS),
}  # fmt: skip
EXPECTED: dict[str, dict[str, Want]] = {
    profile: dict(zip((c.key for c in COMPANIES), row, strict=True))
    for profile, row in _EXPECTED_ROWS.items()
}


# --- prompts -------------------------------------------------------------------------------------


def _item(entry: EvalCompany) -> suggest.ShortlistItem:
    parts = suggest.RuleParts(signal=0.0, stage=0.0, openness=0.0, roles=0.0)  # unused by the prompt
    return suggest.ShortlistItem(entry.company, parts, (), entry.roles)


def company_block(entry: EvalCompany, rubric: RubricName) -> str:
    block = suggest.company_message(_item(entry))
    if rubric == "new":
        return block
    roles_header = "Open engineering roles matching the candidate's filter:"
    return block.replace(roles_header, f"Recent signals:\n- none in the last 30 days\n{roles_header}")


def rubric_text(rubric: RubricName) -> str:
    return OLD_RUBRIC if rubric == "old" else suggest.RUBRIC


def build_messages(
    rubric: RubricName, profile: CandidateProfile, entry: EvalCompany
) -> list[ChatCompletionMessageParam]:
    return [
        {"role": "system", "content": rubric_text(rubric)},
        {"role": "user", "content": profile_message(profile)},
        {"role": "user", "content": company_block(entry, rubric)},
    ]


# --- estimate ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Estimate:
    calls: int
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    cost_usd: float | None

    def summary(self, model: str) -> str:
        cost = f"${self.cost_usd:.4f}" if self.cost_usd is not None else "unknown (no price)"
        return (
            f"suggest generality estimate: {self.calls} calls; ~{self.input_tokens:,} in "
            f"({self.cached_tokens:,} cacheable) / ~{self.output_tokens:,} out; {model}: {cost}"
        )


def estimate(
    tokenizer: Tokenizer, model: str, *, repeat: int, rubrics: Sequence[RubricName] = BOTH
) -> Estimate:
    calls = inputs = cacheable = 0
    for rubric in rubrics:
        for profile in PROFILES.values():
            prefix = count(tokenizer, rubric_text(rubric)) + count(tokenizer, profile_message(profile))
            n = len(COMPANIES) * repeat
            calls += n
            inputs += repeat * sum(
                prompt_tokens(tokenizer, build_messages(rubric, profile, c)) for c in COMPANIES
            )
            cacheable += prefix * (n - 1) if prefix >= CACHE_MIN_TOKENS else 0
    output = suggest.EXPECTED_OUTPUT_TOKENS * calls
    cost = llm.estimate_cost(model, inputs, cacheable, output)
    return Estimate(calls, inputs, cacheable, output, float(cost) if cost is not None else None)


# --- run -----------------------------------------------------------------------------------------

Scores = dict[str, dict[str, dict[str, list[int]]]]  # rubric -> profile -> company key -> fits


async def run(
    client: AsyncOpenAI,
    *,
    model: str,
    tokenizer: Tokenizer,
    repeat: int,
    budget: TokenBudget,
    ledger: llm.LlmLedger,
    concurrency: int = suggest.CONCURRENCY,
    rubrics: Sequence[RubricName] = BOTH,
) -> tuple[Scores, int]:
    """Every rubric x profile x company, `repeat` times. Returns the fits and the failed-call count."""
    semaphore = asyncio.Semaphore(concurrency)
    scores: Scores = {r: {p: {c.key: [] for c in COMPANIES} for p in PROFILES} for r in rubrics}
    failed = 0

    async def one(rubric: RubricName, profile_name: str, entry: EvalCompany) -> None:
        nonlocal failed
        messages = build_messages(rubric, PROFILES[profile_name], entry)
        reserve = prompt_tokens(tokenizer, messages) + suggest.MAX_OUTPUT_TOKENS
        if not budget.reserve(reserve):
            failed += 1
            return
        options = {
            "prompt_cache_key": f"suggest-generality-{rubric}-{profile_name}",
            "max_completion_tokens": suggest.MAX_OUTPUT_TOKENS,
            **OPTIONS,
        }
        async with semaphore:
            try:
                result, call = await llm.parse(
                    client,
                    model=model,
                    messages=messages,
                    schema=suggest.SuggestResult,
                    purpose="suggest-generality",
                    ledger=ledger,
                    options=options,
                )
            except llm.LlmError as exc:
                budget.settle(reserve, exc.call.input_tokens + exc.call.output_tokens if exc.call else 0)
                failed += 1
                return
        budget.settle(reserve, call.input_tokens + call.output_tokens)
        scores[rubric][profile_name][entry.key].append(result.fit)

    await asyncio.gather(
        *(one(r, p, c) for r in rubrics for p in PROFILES for c in COMPANIES for _ in range(repeat))
    )
    return scores, failed


# --- metrics -------------------------------------------------------------------------------------


def matches(fit: float, want: Want) -> bool:
    found = band(fit)
    return found in ("plausible", "strong") if want == "plausible+" else found == want


def band(fit: float) -> Band:
    return "strong" if fit >= 75 else "plausible" if fit >= 50 else "weak"


@dataclass(frozen=True)
class ProfileMetrics:
    correct: int
    scored: int
    stdev: float
    low: float
    high: float
    separation: float | None  # mean expected-strong fit minus mean expected-weak fit

    @property
    def accuracy(self) -> float:
        return self.correct / self.scored if self.scored else 0.0


def mean_fits(fits: Mapping[str, Sequence[int]]) -> dict[str, float]:
    """Company key -> its average fit (companies without any fit are left out)."""
    return {key: statistics.fmean(values) for key, values in fits.items() if values}


def profile_metrics(fits: Mapping[str, Sequence[int]], expected: Mapping[str, Want]) -> ProfileMetrics:
    means = mean_fits(fits)
    values = list(means.values())
    by_band = {b: [means[k] for k in means if expected[k] == b] for b in BANDS}
    separation = (
        statistics.fmean(by_band["strong"]) - statistics.fmean(by_band["weak"])
        if by_band["strong"] and by_band["weak"]
        else None
    )
    return ProfileMetrics(
        correct=sum(1 for key, fit in means.items() if matches(fit, expected[key])),
        scored=len(means),
        stdev=statistics.pstdev(values) if values else 0.0,
        low=min(values, default=0.0),
        high=max(values, default=0.0),
        separation=separation,
    )


@dataclass(frozen=True)
class Verdict:
    not_worse: bool  # new accuracy >= old for every profile
    better: bool  # new correct pairs > old overall

    @property
    def passed(self) -> bool:
        return self.not_worse and self.better


def verdict(metrics: Mapping[str, Mapping[str, ProfileMetrics]]) -> Verdict:
    old, new = metrics["old"], metrics["new"]
    not_worse = all(new[p].accuracy >= old[p].accuracy for p in PROFILES)
    better = sum(m.correct for m in new.values()) > sum(m.correct for m in old.values())
    return Verdict(not_worse, better)


def all_metrics(scores: Scores) -> dict[str, dict[str, ProfileMetrics]]:
    return {r: {p: profile_metrics(scores[r][p], EXPECTED[p]) for p in PROFILES} for r in scores}


def format_report(scores: Scores, *, detail: bool = True) -> str:
    metrics = all_metrics(scores)
    lines = ["suggest generality: band accuracy, spread (sd, range) and separation (strong - weak mean)"]
    for profile in PROFILES:
        lines.append(f"  {profile}:")
        for rubric in metrics:
            m = metrics[rubric][profile]
            sep = f"{m.separation:+.1f}" if m.separation is not None else "n/a"
            lines.append(
                f"    {rubric}: {m.correct}/{m.scored} correct ({m.accuracy:.0%}); "
                f"sd {m.stdev:.1f}, range {m.low:.0f}-{m.high:.0f}; separation {sep}"
            )
    for rubric in metrics:
        correct = sum(m.correct for m in metrics[rubric].values())
        scored = sum(m.scored for m in metrics[rubric].values())
        lines.append(f"  overall {rubric}: {correct}/{scored} correct")
    if set(metrics) == set(BOTH):
        v = verdict(metrics)
        yes = {True: "yes", False: "no"}
        lines.append(
            f"  verdict: {'PASS' if v.passed else 'FAIL'} "
            f"(not worse for any profile: {yes[v.not_worse]}; better overall: {yes[v.better]})"
        )
    if detail:
        lines.append(f"  pairs (expected: {' -> '.join(metrics)} fit, * = band right):")
        for profile in PROFILES:
            fits = [mean_fits(scores[r][profile]) for r in metrics]
            for entry in COMPANIES:
                want = EXPECTED[profile][entry.key]
                cells = []
                for means in fits:
                    fit = means.get(entry.key)
                    cells.append("--" if fit is None else f"{fit:.0f}{'*' if matches(fit, want) else ' '}")
                row = " -> ".join(f"{c:>4}" for c in cells)
                lines.append(f"    {profile:<8} {entry.key:<20} {want:<9}: {row}")
    return "\n".join(lines)


# --- CLI -----------------------------------------------------------------------------------------


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="evals.suggest_generality", description=DESCRIPTION)
    parser.add_argument("--estimate", action="store_true", help="calls, tokens and cost only; no LLM")
    parser.add_argument("--repeat", type=int, default=1, help="calls per pair (fits are averaged)")
    parser.add_argument("--model", help="default: RANK_MODEL")
    parser.add_argument(
        "--max-tokens", type=int, default=DEFAULT_MAX_TOKENS, help="cap for all calls together"
    )
    parser.add_argument("--rubric", choices=["old", "new", "both"], default="both", help="default: both")
    parser.add_argument("--no-save", action="store_true", help="do not write the result file")
    args = parser.parse_args(argv)
    if args.repeat < 1 or args.max_tokens < 1:
        parser.error("--repeat and --max-tokens must be positive")
    return args


async def _main(args: argparse.Namespace, settings: Settings) -> int:
    model = args.model or settings.rank_model
    if model is None:
        print("RANK_MODEL is not set: put it in .env or pass --model.", file=sys.stderr)
        return 2
    async with PoliteClient() as http:
        await ensure_encoding_file(http)
    tokenizer = load_tokenizer()
    rubrics: tuple[RubricName, ...] = BOTH if args.rubric == "both" else (args.rubric,)
    plan = estimate(tokenizer, model, repeat=args.repeat, rubrics=rubrics)
    print(plan.summary(model))
    if args.estimate:
        return 0
    if settings.openai_api_key is None:
        print("OPENAI_API_KEY is not set: put it in .env.", file=sys.stderr)
        return 2
    client = AsyncOpenAI(api_key=settings.require("openai_api_key"))
    ledger = llm.LlmLedger()
    budget = TokenBudget(args.max_tokens)
    try:
        scores, failed = await run(
            client,
            model=model,
            tokenizer=tokenizer,
            repeat=args.repeat,
            budget=budget,
            ledger=ledger,
            rubrics=rubrics,
        )
    finally:
        await client.close()
    print(format_report(scores))
    print(
        f"  calls {len(ledger.calls)}, failed or over budget {failed}; "
        f"tokens {budget.used:,}; cost ${ledger.cost_usd:.4f}"
    )
    if not args.no_save:
        result = OUT / f"suggest_generality_{args.rubric}.json"  # one file per choice: no overwrites
        OUT.mkdir(exist_ok=True)
        saved = {"model": model, "repeat": args.repeat, "at": datetime.now(UTC).isoformat(), "scores": scores}
        result.write_text(json.dumps(saved, indent=1))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    if refuse_in_ci("evals.suggest_generality"):
        return 2
    args = _parse_args(argv)
    return asyncio.run(_main(args, Settings()))


if __name__ == "__main__":
    raise SystemExit(main())
