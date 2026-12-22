"""evals.suggest_generality: the invented dataset, prompts, metrics and the run loop (no network)."""

import pytest

from evals import suggest_generality as gen
from jobagent.pipeline import suggest
from jobagent.pipeline.rank import TokenBudget
from jobagent.pipeline.suggest import SuggestResult
from tests.llm_fakes import FakeOpenAI, WordTokenizer, completion

KEYS = [c.key for c in gen.COMPANIES]


def answer(fit: int = 60) -> object:
    return completion(SuggestResult(fit=fit, why_you="Your pipeline work.", angle="Ask about scale."))


# --- the dataset ---------------------------------------------------------------------------------


def test_three_profiles_by_the_same_sixteen_companies_each_with_a_band() -> None:
    assert set(gen.PROFILES) == {"backend", "frontend", "ml"}
    assert len(gen.COMPANIES) == 16
    assert len(set(KEYS)) == 16
    for profile in gen.PROFILES:
        assert list(gen.EXPECTED[profile]) == KEYS
        assert set(gen.EXPECTED[profile].values()) <= {*gen.BANDS, "plausible+"}


def test_the_backend_profile_has_strong_companies_outside_finance_and_a_weak_finance_one() -> None:
    finance = {c.key for c in gen.COMPANIES if c.finance}
    expected = gen.EXPECTED["backend"]
    assert sum(1 for k, b in expected.items() if b == "strong" and k not in finance) >= 3
    assert any(expected[k] == "weak" for k in finance)


def test_the_backend_profile_has_one_payments_job_not_a_specialty() -> None:
    backend = gen.PROFILES["backend"]
    assert "payments" in backend.domains
    assert sum(1 for p in backend.notable_projects if "payment" in p.lower()) == 1
    assert len(backend.roles) >= 3


def test_every_profile_has_each_band_somewhere() -> None:
    for profile in gen.PROFILES:
        assert {"strong", "weak"} <= set(gen.EXPECTED[profile].values())


def test_the_data_is_invented_and_differs_from_the_rubric_examples() -> None:
    text = " ".join(
        f"{c.company.name} {c.company.niche} {c.company.one_liner} {' '.join(c.roles)}" for c in gen.COMPANIES
    ).lower()
    for word in ("saxo", "saturn", "crustdata", "vineyard", "refrigerated", "hearing aid", "api testing",
                 "warehouse picking", "social audio", "beekeep"):  # fmt: skip
        assert word not in text


# --- prompts -------------------------------------------------------------------------------------


def test_each_rubric_gets_its_own_system_prompt_and_company_block() -> None:
    profile, entry = gen.PROFILES["backend"], gen.COMPANIES[0]
    old = gen.build_messages("old", profile, entry)
    new = gen.build_messages("new", profile, entry)
    assert old[0].get("content") == gen.OLD_RUBRIC
    assert new[0].get("content") == suggest.RUBRIC
    assert "3. Timing" in gen.OLD_RUBRIC  # the frozen main rubric
    assert "Recent signals:\n- none in the last 30 days" in str(old[2].get("content"))
    assert "Recent signals" not in str(new[2].get("content"))
    assert old[1] == new[1]  # the same profile message


# --- metrics -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fit", "expected"), [(75, "strong"), (74.9, "plausible"), (50, "plausible"), (49, "weak")]
)
def test_bands(fit: float, expected: str) -> None:
    assert gen.band(fit) == expected


def test_profile_metrics_average_repeats_and_skip_missing_fits() -> None:
    expected: dict[str, gen.Band] = {"a": "strong", "b": "weak", "c": "plausible", "d": "weak"}
    fits = {"a": [80, 90], "b": [30], "c": [40], "d": []}
    m = gen.profile_metrics(fits, expected)
    assert (m.correct, m.scored) == (2, 3)  # a (85) and b (30) right, c (40) wrong, d not scored
    assert (m.low, m.high) == (30, 85)
    assert m.separation == 55
    assert m.stdev == pytest.approx(23.9, abs=0.1)


def metrics(
    old_correct: dict[str, int], new_correct: dict[str, int]
) -> dict[str, dict[str, gen.ProfileMetrics]]:
    def m(correct: int) -> gen.ProfileMetrics:
        return gen.ProfileMetrics(correct, 12, 10.0, 20, 90, 30.0)

    return {
        "old": {p: m(n) for p, n in old_correct.items()},
        "new": {p: m(n) for p, n in new_correct.items()},
    }


def test_verdict_passes_only_when_no_profile_is_worse_and_the_total_is_better() -> None:
    old = {"backend": 6, "frontend": 8, "ml": 7}
    assert gen.verdict(metrics(old, {"backend": 9, "frontend": 8, "ml": 7})).passed
    assert not gen.verdict(metrics(old, old)).passed  # not better
    worse = gen.verdict(metrics(old, {"backend": 12, "frontend": 7, "ml": 7}))
    assert (worse.not_worse, worse.better, worse.passed) == (False, True, False)


# --- estimate and run ----------------------------------------------------------------------------


def test_estimate_counts_every_call() -> None:
    plan = gen.estimate(WordTokenizer(), "gpt-5.4-mini", repeat=2)
    assert plan.calls == 2 * 3 * 16 * 2
    assert plan.output_tokens == plan.calls * suggest.EXPECTED_OUTPUT_TOKENS
    assert plan.cost_usd is not None
    assert "192 calls" in plan.summary("gpt-5.4-mini")
    assert gen.estimate(WordTokenizer(), "gpt-5.4-mini", repeat=1, rubrics=("new",)).calls == 48


async def test_run_scores_every_pair_for_both_rubrics() -> None:
    fake = FakeOpenAI(*[answer(80) for _ in range(96)])
    scores, failed = await gen.run(
        fake.client,
        model="gpt-5.4-mini",
        tokenizer=WordTokenizer(),
        repeat=1,
        budget=TokenBudget(10_000_000),
        ledger=gen.llm.LlmLedger(),
    )
    assert failed == 0
    assert len(fake.requests) == 96
    for rubric in ("old", "new"):
        for profile in gen.PROFILES:
            assert all(scores[rubric][profile][k] == [80] for k in KEYS)
    assert all(r["reasoning_effort"] == "low" for r in fake.requests)
    report = gen.format_report(scores)
    assert "overall old: " in report
    assert "verdict: FAIL" in report  # identical scores: not better


async def test_run_stops_at_the_token_cap() -> None:
    fake = FakeOpenAI()
    scores, failed = await gen.run(
        fake.client,
        model="gpt-5.4-mini",
        tokenizer=WordTokenizer(),
        repeat=1,
        budget=TokenBudget(10),
        ledger=gen.llm.LlmLedger(),
    )
    assert (failed, len(fake.requests)) == (96, 0)
    assert gen.mean_fits(scores["new"]["ml"]) == {}


def test_the_role_cases_for_the_backend_profile() -> None:
    by_key = {c.key: c for c in gen.COMPANIES}
    backend = gen.EXPECTED["backend"]
    assert by_key["sensor-replay"].roles == ()  # no roles: judged on the product
    assert backend["sensor-replay"] == "strong"
    stack = {s.lower() for s in gen.PROFILES["backend"].primary_stack}
    other_language = by_key["delivery-order-sync"].roles
    assert all("backend" in r.lower() and not any(s in r.lower() for s in stack) for r in other_language)
    assert backend["delivery-order-sync"] == "strong"  # a small deduction, never weak by itself
    assert not any("backend" in r.lower() for r in by_key["freight-matching"].roles)
    assert backend["freight-matching"] == "weak"  # only other disciplines
    assert by_key["clinic-data-platform"].roles == ("Data Platform Engineer (Python, streaming pipelines)",)
    assert backend["clinic-data-platform"] == "plausible+"


@pytest.mark.parametrize(
    ("fit", "want", "right"),
    [(80, "plausible+", True), (55, "plausible+", True), (49, "plausible+", False), (80, "strong", True)],
)
def test_plausible_plus_accepts_plausible_or_strong(fit: float, want: gen.Want, right: bool) -> None:
    assert gen.matches(fit, want) is right


async def test_run_can_score_one_rubric_only() -> None:
    fake = FakeOpenAI(*[answer(80) for _ in range(48)])
    scores, failed = await gen.run(
        fake.client,
        model="gpt-5.4-mini",
        tokenizer=WordTokenizer(),
        repeat=1,
        budget=TokenBudget(10_000_000),
        ledger=gen.llm.LlmLedger(),
        rubrics=("new",),
    )
    assert (failed, len(fake.requests), set(scores)) == (0, 48, {"new"})
    report = gen.format_report(scores)
    assert "overall new: " in report
    assert "verdict" not in report


def test_refuses_in_ci(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("CI", "true")
    assert gen.main(["--estimate"]) == 2
    assert "run it locally" in capsys.readouterr().err


def test_bad_flags() -> None:
    with pytest.raises(SystemExit):
        gen._parse_args(["--repeat", "0"])
