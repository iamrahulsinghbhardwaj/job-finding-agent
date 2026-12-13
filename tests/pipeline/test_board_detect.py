"""Board detection without a database: extraction, matching, validation, order.

Fixtures (tests/fixtures/boards/) are trimmed from one live read on 13 Dec 2026: Vercel (Greenhouse),
Palantir (Lever), Linear (Ashby) and PostHog (no board link), plus each board API's answer for a token
that does not exist. Other sites below are made up.
"""

import json
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from jobagent.core.http import PoliteClient
from jobagent.core.models import Platform
from jobagent.db.board_checks import BLOCKED, FAILED, FOUND, MISMATCH, NOT_FOUND, Candidate
from jobagent.pipeline.board_detect import (
    MAX_PAGES,
    BoardRef,
    Detection,
    batch_start,
    board_refs,
    careers_paths,
    company_keys,
    detect,
    order_candidates,
    page_boards,
    resembles,
    site_root,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
BOARDS = FIXTURES / "boards"
GH_JOBS = json.loads((FIXTURES / "greenhouse_stripe.json").read_text())
LEVER_JOBS = json.loads((FIXTURES / "lever_palantir.json").read_text())
ASHBY_JOBS = json.loads((FIXTURES / "ashby_openai.json").read_text())
GH_API = "https://boards-api.greenhouse.io/v1/boards"
LEVER_API = "https://api.lever.co/v0/postings"
ASHBY_API = "https://api.ashbyhq.com/posting-api/job-board"
ALLOW_ALL = "User-agent: *\nAllow: /\n"
HOME = '<html><body><nav><a href="/careers">Careers</a></nav></body></html>'


def page(name: str) -> str:
    return (BOARDS / name).read_text()


def gh(tenant: str) -> BoardRef:
    return BoardRef(Platform.GREENHOUSE, tenant)


def lever(tenant: str) -> BoardRef:
    return BoardRef(Platform.LEVER, tenant)


def ashby(tenant: str) -> BoardRef:
    return BoardRef(Platform.ASHBY, tenant)


def candidate(slug: str, website: str, *, name: str | None = None, **fields: Any) -> Candidate:
    values: dict[str, Any] = {"yc_batch": "W24", "regions": ()} | fields
    return Candidate(1, slug, name or slug.title(), website, values["yc_batch"], tuple(values["regions"]))


# --- board references --------------------------------------------------------------------------


def test_live_pages_yield_their_own_board() -> None:
    assert set(board_refs(page("vercel_careers.html"))) == {gh("vercel")}
    assert set(board_refs(page("palantir_careers.html"))) == {lever("palantir")}
    assert set(board_refs(page("linear_careers.html"))) == {ashby("linear")}
    assert board_refs(page("posthog_careers.html")) == {}


@pytest.mark.parametrize(
    ("text", "ref"),
    [
        ('<a href="https://boards.greenhouse.io/acme">', gh("acme")),
        ('<a href="https://job-boards.greenhouse.io/acme/jobs/123?gh_src=x">', gh("acme")),
        ('<iframe src="https://boards.greenhouse.io/embed/job_board?for=acme&b=x">', gh("acme")),
        ('<script src="https://boards.greenhouse.io/embed/job_board/js?for=acme"></script>', gh("acme")),
        ('fetch("https://boards-api.greenhouse.io/v1/boards/acme/jobs")', gh("acme")),
        ("<a href='https://jobs.lever.co/acme/1a2b-3c'>", lever("acme")),
        ('"https://api.lever.co/v0/postings/acme?mode=json"', lever("acme")),
        ('<a href="https://jobs.ashbyhq.com/Acme/embed?version=2">', ashby("Acme")),
        ('"https://api.ashbyhq.com/posting-api/job-board/acme"', ashby("acme")),
        ('{\\"url\\":\\"https:\\/\\/jobs.lever.co\\/acme\\/9\\"}', lever("acme")),  # JSON-escaped
        ('"https:\\u002F\\u002Fjobs.ashbyhq.com\\u002Facme"', ashby("acme")),
        ('<a href="//BOARDS.GREENHOUSE.IO/Acme">', gh("acme")),  # case: one token
    ],
)
def test_board_url_forms(text: str, ref: BoardRef) -> None:
    assert set(board_refs(text)) == {ref}


@pytest.mark.parametrize(
    "text",
    [
        "https://boards.greenhouse.io/embed/job_board",  # embed without ?for=
        "https://boards.greenhouse.io/",
        "https://jobs.lever.co/",
        "https://jobs.ashbyhq.com/?x=1",
        "https://boards.greenhouse.io/<script>",
        "https://example.com/jobs.lever.co.html",
    ],
)
def test_not_board_urls(text: str) -> None:
    assert board_refs(text) == {}


def test_mentions_are_counted_and_merged_case_insensitively() -> None:
    refs = board_refs("jobs.lever.co/Acme/1 jobs.lever.co/acme/2 jobs.ashbyhq.com/acme")
    assert refs == {lever("acme"): 2, ashby("acme"): 1}


def test_footer_partner_and_portfolio_links_are_not_body() -> None:
    html = """
    <main><a href="https://jobs.ashbyhq.com/acme">Open roles</a></main>
    <footer><a href="https://jobs.lever.co/otherco">Our friends are hiring</a>
            <a href="https://jobs.ashbyhq.com/acme">Careers</a></footer>
    <section class="Partners-grid"><a href="https://boards.greenhouse.io/partnerco">x</a></section>
    <div id="portfolio"><a href="https://boards.greenhouse.io/fundco">y</a></div>
    """
    boards = page_boards(html)
    assert boards.body == {ashby("acme"): 1}  # one mention outside the footer
    assert boards.footer == {lever("otherco"), gh("partnerco"), gh("fundco")}
    assert boards.all[0] == ashby("acme")


def test_careers_paths_are_same_site_and_at_most_two() -> None:
    html = """
    <a href="/about">About</a>
    <a href="https://www.acme.com/company/careers/">Careers</a>
    <a href="https://other.com/careers">Elsewhere</a>
    <a href="mailto:jobs@acme.com">Mail</a>
    <a href="/team">Join us</a>
    <a href="/jobs?dept=eng">Jobs</a>
    """
    assert careers_paths(html, "https://acme.com") == ["/company/careers", "/team"]
    assert len(careers_paths(html, "https://acme.com")) == MAX_PAGES - 1
    assert careers_paths("<p>no links</p>", "https://acme.com") == []


# --- matching ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("acme", True),
        ("acmehq", True),
        ("acme-labs", True),
        ("ACME", True),
        ("getacme", True),
        ("rocket", False),
        ("ac", False),  # too short to mean anything
    ],
)
def test_resembles(token: str, expected: bool) -> None:
    keys = company_keys(candidate("acme", "https://www.acme.io", name="Acme, Inc."))
    assert resembles(token, keys) is expected


def test_company_keys_use_slug_name_and_domain() -> None:
    keys = company_keys(candidate("rocket-ai", "https://www.getrocket.com/x", name="Rocket AI"))
    assert keys == ["rocketai", "getrocket"]


def test_site_root() -> None:
    assert site_root("https://www.acme.com/about?x=1") == "https://www.acme.com"
    assert site_root("http://acme.com:8080") == "http://acme.com:8080"
    assert site_root("ftp://acme.com") is None
    assert site_root("acme.com") is None


# --- one company, against mocked sites ---------------------------------------------------------


def mock_site(
    mock: respx.MockRouter,
    root: str,
    pages: dict[str, str | int],
    robots: str | int = ALLOW_ALL,
) -> dict[str, respx.Route]:
    """robots.txt and pages of one site (an int is an HTTP status); other paths are 404."""
    routes = {"/robots.txt": _respond(mock.get(f"{root}/robots.txt"), robots)}
    for path, body in pages.items():
        routes[path] = _respond(mock.get(f"{root}{path}"), body)
    mock.get(url__startswith=root).respond(404)
    return routes


def _respond(route: respx.Route, body: str | int) -> respx.Route:
    return route.respond(body) if isinstance(body, int) else route.respond(200, text=body)


async def run(c: Candidate) -> Detection:
    async with PoliteClient(min_delay=0, max_attempts=1) as http:
        return await detect(http, c)


@pytest.mark.parametrize(
    ("slug", "fixture", "board", "api", "jobs"),
    [
        ("vercel", "vercel_careers.html", gh("vercel"), f"{GH_API}/vercel/jobs", GH_JOBS),
        ("palantir", "palantir_careers.html", lever("palantir"), f"{LEVER_API}/palantir", LEVER_JOBS),
        ("linear", "linear_careers.html", ashby("linear"), f"{ASHBY_API}/linear", ASHBY_JOBS),
    ],
)
async def test_finds_each_board_type(slug: str, fixture: str, board: BoardRef, api: str, jobs: Any) -> None:
    root = f"https://{slug}.example"
    with respx.mock(assert_all_called=False) as mock:
        api_route = mock.get(url__startswith=api).respond(200, json=jobs)
        routes = mock_site(mock, root, {"/": HOME, "/careers": page(fixture)})
        result = await run(candidate(slug, root))
    assert result == Detection(FOUND, "token", boards=((board, 20),))
    assert routes["/careers"].call_count == 1
    assert api_route.call_count == 1


async def test_site_without_a_board_is_not_found() -> None:
    root = "https://posthog.example"
    with respx.mock(assert_all_called=False) as mock:
        routes = mock_site(mock, root, {"/": HOME, "/careers": page("posthog_careers.html")})
        result = await run(candidate("posthog", root))
    assert result == Detection(NOT_FOUND, "no_board")
    assert routes["/careers"].call_count == 1


async def test_default_careers_paths_when_the_homepage_links_none() -> None:
    root = "https://acme.example"
    with respx.mock(assert_all_called=False) as mock:
        routes = mock_site(mock, root, {"/": "<p>hi</p>", "/careers": 404, "/jobs": "<p>none</p>"})
        result = await run(candidate("acme", root))
    assert result.outcome == NOT_FOUND
    assert (routes["/careers"].call_count, routes["/jobs"].call_count) == (1, 1)


async def test_homepage_with_its_own_board_skips_careers_pages() -> None:
    root = "https://acme.example"
    home = '<script src="https://boards.greenhouse.io/embed/job_board/js?for=acme"></script>' + HOME
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{GH_API}/acme/jobs").respond(200, json=GH_JOBS)
        routes = mock_site(mock, root, {"/": home, "/careers": "<p>x</p>"})
        result = await run(candidate("acme", root))
    assert result.boards == ((gh("acme"), 20),)
    assert routes["/careers"].call_count == 0


async def test_another_companys_board_in_the_footer_is_a_mismatch() -> None:
    root = "https://acme.example"
    careers = (
        '<main>We will post roles soon.</main><footer><a href="https://jobs.lever.co/otherco">x</a></footer>'
    )
    with respx.mock(assert_all_called=False) as mock:
        board_api = mock.get(url__startswith=LEVER_API).respond(200, json=LEVER_JOBS)
        mock_site(mock, root, {"/": HOME, "/careers": careers})
        result = await run(candidate("acme", root))
    assert result == Detection(MISMATCH, "mismatch")
    assert board_api.call_count == 0  # never validated, never saved


async def test_only_board_in_the_body_matches_even_with_an_unrelated_token() -> None:
    root = "https://rocket.example"
    careers = '<main><a href="https://jobs.ashbyhq.com/rkt-labs">Open roles</a></main>'
    with respx.mock(assert_all_called=False) as mock:
        mock.get(url__startswith=f"{ASHBY_API}/rkt-labs").respond(200, json=ASHBY_JOBS)
        mock_site(mock, root, {"/": HOME, "/careers": careers})
        result = await run(candidate("rocket", root))
    assert result == Detection(FOUND, "only_board", boards=((ashby("rkt-labs"), 20),))


async def test_two_unrelated_body_boards_are_a_mismatch() -> None:
    root = "https://rocket.example"
    careers = '<a href="https://jobs.ashbyhq.com/rkt-labs">a</a><a href="https://jobs.lever.co/zeta">b</a>'
    with respx.mock(assert_all_called=False) as mock:
        mock_site(mock, root, {"/": HOME, "/careers": careers})
        result = await run(candidate("rocket", root))
    assert result.outcome == MISMATCH


async def test_greenhouse_board_name_matches_the_company() -> None:
    root = "https://vercel.example"
    careers = (
        '<a href="https://boards.greenhouse.io/zeitinc">Jobs</a><a href="https://jobs.lever.co/x1">x</a>'
    )
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{GH_API}/zeitinc").respond(200, text=page("greenhouse_board_vercel.json"))
        mock.get(f"{GH_API}/zeitinc/jobs").respond(200, json=GH_JOBS)
        mock_site(mock, root, {"/": HOME, "/careers": careers})
        result = await run(candidate("vercel", root))
    assert result == Detection(FOUND, "board_name", boards=((gh("zeitinc"), 20),))


async def test_empty_board_counts_as_found() -> None:
    root = "https://acme.example"
    careers = '<a href="https://jobs.ashbyhq.com/acme">Jobs</a>'
    with respx.mock(assert_all_called=False) as mock:
        mock.get(url__startswith=f"{ASHBY_API}/acme").respond(200, json={"jobs": []})
        mock_site(mock, root, {"/": HOME, "/careers": careers})
        result = await run(candidate("acme", root))
    assert result == Detection(FOUND, "token", boards=((ashby("acme"), 0),))


@pytest.mark.parametrize(
    ("link", "api", "status", "body"),
    [
        ("https://boards.greenhouse.io/acme", f"{GH_API}/acme/jobs", 404, "greenhouse_missing.json"),
        ("https://jobs.lever.co/acme", f"{LEVER_API}/acme", 404, "lever_missing.json"),
        ("https://jobs.ashbyhq.com/acme", f"{ASHBY_API}/acme", 404, "ashby_missing.txt"),
    ],
)
async def test_token_that_does_not_exist_is_not_saved(link: str, api: str, status: int, body: str) -> None:
    root = "https://acme.example"
    with respx.mock(assert_all_called=False) as mock:
        mock.get(url__startswith=api).respond(status, text=page(body))
        mock_site(mock, root, {"/": HOME, "/careers": f'<a href="{link}">Jobs</a>'})
        result = await run(candidate("acme", root))
    assert result == Detection(NOT_FOUND, "invalid_board")


@pytest.mark.parametrize(
    ("ashby_jobs", "kept"),
    [
        ({"jobs": []}, [(gh("acme"), 20)]),  # keep the one with jobs
        (ASHBY_JOBS, [(gh("acme"), 20), (ashby("acme"), 20)]),  # both have jobs: keep both
    ],
)
async def test_two_platforms_keep_the_ones_with_jobs(ashby_jobs: Any, kept: list[Any]) -> None:
    root = "https://acme.example"
    careers = '<a href="https://boards.greenhouse.io/acme">a</a><a href="https://jobs.ashbyhq.com/acme">b</a>'
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{GH_API}/acme/jobs").respond(200, json=GH_JOBS)
        mock.get(url__startswith=f"{ASHBY_API}/acme").respond(200, json=ashby_jobs)
        mock_site(mock, root, {"/": HOME, "/careers": careers})
        result = await run(candidate("acme", root))
    assert result.outcome == FOUND
    assert sorted(result.boards) == sorted(kept)


async def test_two_empty_boards_keep_one() -> None:
    root = "https://acme.example"
    careers = '<a href="https://boards.greenhouse.io/acme">a</a><a href="https://jobs.lever.co/acme">b</a>'
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{GH_API}/acme/jobs").respond(200, json={"jobs": []})
        mock.get(url__startswith=f"{LEVER_API}/acme").respond(200, json=[])
        mock_site(mock, root, {"/": HOME, "/careers": careers})
        result = await run(candidate("acme", root))
    assert result.boards == ((gh("acme"), 0),)


async def test_robots_disallowed_pages_are_never_fetched() -> None:
    root = "https://acme.example"
    robots = "User-agent: *\nDisallow: /careers\nDisallow: /jobs\n"
    with respx.mock(assert_all_called=False) as mock:
        routes = mock_site(mock, root, {"/": HOME, "/careers": page("vercel_careers.html")}, robots=robots)
        result = await run(candidate("acme", root))
    assert result.outcome == NOT_FOUND
    assert routes["/careers"].call_count == 0


async def test_missing_robots_txt_allows_everything() -> None:
    root = "https://acme.example"
    with respx.mock(assert_all_called=False) as mock:
        mock.get(url__startswith=f"{ASHBY_API}/acme").respond(200, json=ASHBY_JOBS)
        mock_site(
            mock, root, {"/": HOME, "/careers": '<a href="https://jobs.ashbyhq.com/acme">j</a>'}, robots=404
        )
        result = await run(candidate("acme", root))
    assert result.outcome == FOUND


@pytest.mark.parametrize(
    ("pages", "robots", "reason"),
    [
        ({"/": 403}, ALLOW_ALL, "site_403"),
        ({}, 403, "site_403"),
        ({"/": "<title>Just a moment...</title>"}, ALLOW_ALL, "challenge"),
        ({"/": HOME, "/careers": 403}, ALLOW_ALL, "site_403"),
    ],
)
async def test_a_block_stops_the_company(pages: dict[str, str | int], robots: str | int, reason: str) -> None:
    root = "https://acme.example"
    with respx.mock(assert_all_called=False) as mock:
        mock_site(mock, root, pages, robots=robots)
        result = await run(candidate("acme", root))
    assert result == Detection(BLOCKED, reason)


async def test_a_board_api_403_is_blocked() -> None:
    root = "https://acme.example"
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{GH_API}/acme/jobs").respond(403)
        mock_site(mock, root, {"/": HOME, "/careers": '<a href="https://boards.greenhouse.io/acme">j</a>'})
        result = await run(candidate("acme", root))
    assert (result.outcome, result.reason) == (BLOCKED, "board_403")


async def test_server_errors_are_failed_not_blocked() -> None:
    root = "https://acme.example"
    with respx.mock(assert_all_called=False) as mock:
        mock_site(mock, root, {"/": 503})
        result = await run(candidate("acme", root))
    assert (result.outcome, result.reason) == (FAILED, "fetch")
    assert result.error is not None
    assert "acme.example" in result.error  # host and status only


async def test_bad_website_is_not_found_without_requests() -> None:
    with respx.mock(assert_all_called=False) as mock:
        result = await run(candidate("acme", "not a url"))
        calls = len(mock.calls)
    assert (result, calls) == (Detection(NOT_FOUND, "no_website"), 0)


async def test_unexpected_html_does_not_crash() -> None:
    root = "https://acme.example"
    with respx.mock(assert_all_called=False) as mock:
        mock_site(mock, root, {"/": "\x00<<<>>>", "/careers": httpx.Response(200).text})
        result = await run(candidate("acme", root))
    assert result.outcome == NOT_FOUND


# --- redirects ---------------------------------------------------------------------------------


def redirect(to: str) -> httpx.Response:
    return httpx.Response(302, headers={"Location": to})


async def test_redirect_to_a_board_host_is_a_match_by_itself() -> None:
    root = "https://rocket.example"
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{root}/careers").mock(return_value=redirect("https://jobs.ashbyhq.com/rkt-labs"))
        mock.get("https://jobs.ashbyhq.com/rkt-labs").respond(200, text="<p>board page</p>")
        mock.get(url__startswith=f"{ASHBY_API}/rkt-labs").respond(200, json=ASHBY_JOBS)
        mock_site(mock, root, {"/": HOME})
        result = await run(candidate("rocket", root))
        paths = [call.request.url.path for call in mock.calls if call.request.url.host == "rocket.example"]
    assert result == Detection(FOUND, "redirect", boards=((ashby("rkt-labs"), 20),))
    assert paths == ["/robots.txt", "/", "/careers"]  # stopped at the redirect: /jobs never asked


async def test_redirect_within_the_company_site_is_parsed() -> None:
    root = "https://acme.example"
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{root}/careers").mock(return_value=redirect("https://www.acme.example/company/jobs"))
        mock.get("https://www.acme.example/company/jobs").respond(
            200, text='<a href="https://jobs.lever.co/acme">Open roles</a>'
        )
        mock.get(url__startswith=f"{LEVER_API}/acme").respond(200, json=LEVER_JOBS)
        mock_site(mock, root, {"/": HOME})
        result = await run(candidate("acme", root))
    assert result == Detection(FOUND, "token", boards=((lever("acme"), 20),))


async def test_redirect_to_another_site_is_discarded_unparsed() -> None:
    root = "https://acme.example"
    elsewhere = "https://pages.example.org/acme-careers"
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{root}/careers").mock(return_value=redirect(elsewhere))
        mock.get(elsewhere).respond(200, text='<a href="https://jobs.lever.co/acme">Open roles</a>')
        board_api = mock.get(url__startswith=LEVER_API).respond(200, json=LEVER_JOBS)
        mock_site(mock, root, {"/": HOME, "/jobs": "<p>none</p>"})
        result = await run(candidate("acme", root))
    assert result == Detection(NOT_FOUND, "no_board")  # the board link on the other site is ignored
    assert board_api.call_count == 0


async def test_homepage_redirect_to_a_board_host() -> None:
    root = "https://acme.example"
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{root}/").mock(return_value=redirect("https://job-boards.greenhouse.io/acmeinc"))
        mock.get("https://job-boards.greenhouse.io/acmeinc").respond(200, text="<p>board</p>")
        mock.get(f"{GH_API}/acmeinc/jobs").respond(200, json=GH_JOBS)
        careers = mock.get(f"{root}/careers").respond(200, text="<p>x</p>")
        mock_site(mock, root, {})
        result = await run(candidate("acme", root))
    assert result == Detection(FOUND, "redirect", boards=((gh("acmeinc"), 20),))
    assert careers.call_count == 0


# --- order -------------------------------------------------------------------------------------


def test_order_older_batches_by_region_then_the_newest_two_then_upcoming() -> None:
    def c(i: int, batch: str | None, *regions: str) -> Candidate:
        return Candidate(i, f"c{i}", f"C{i}", "https://x.example", batch, regions)

    items = [
        c(1, "W23", "United States of America"),
        c(2, "S24", "Europe"),
        c(3, "W24", "India"),
        c(4, "F25", "Remote", "India"),
        c(5, "F26", "United States of America"),  # newest started: after every older batch
        c(6, "W27"),  # upcoming: not checked (held back by run_detection); last if given
        c(7, "S26", "India"),  # second newest started
        c(8, None, "Remote"),
        c(9, "X25", "Europe"),
    ]
    ordered = [x.company_id for x in order_candidates(items, date(2026, 12, 13))]
    # older: remote (F25, then no batch), India, Europe (newest first), rest; then F26, S26; then W27
    assert ordered == [4, 8, 3, 9, 2, 1, 5, 7, 6]


def test_order_puts_hiring_companies_first_within_each_group() -> None:
    def c(i: int, batch: str | None, hiring: bool | None, *regions: str) -> Candidate:
        return Candidate(i, f"c{i}", f"C{i}", "https://x.example", batch, regions, hiring)

    items = [
        c(1, "F25", False, "India"),
        c(2, "W23", True, "India"),  # older batch, but hiring: before F25 within India
        c(3, "S24", None, "India"),  # unknown counts as not hiring
        c(4, "W23", True, "Remote"),  # remote group still before India
        c(5, "F26", False),
        c(6, "S26", True),  # newest two: hiring first too
        c(7, "W24", True),  # older, the rest: hiring, yet after every region group
    ]
    ordered = [x.company_id for x in order_candidates(items, date(2026, 12, 13))]
    assert ordered == [4, 2, 1, 3, 7, 6, 5]


def test_batch_start_only_for_upcoming_batches() -> None:
    today = date(2026, 12, 13)
    assert batch_start(candidate("a", "https://a.example", yc_batch="W27"), today) == date(2027, 1, 1)
    assert batch_start(candidate("a", "https://a.example", yc_batch="F26"), today) is None
    assert batch_start(candidate("a", "https://a.example", yc_batch=None), today) is None
    assert batch_start(candidate("a", "https://a.example", yc_batch="W27"), date(2027, 1, 1)) is None
