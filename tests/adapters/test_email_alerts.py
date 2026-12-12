"""Job-alert emails (adapters/email_alerts.py), against a fake inbox: no network.

Messages are built as Gmail API resources (base64 HTML body, headers in Gmail's order). The job
markup in alert_html() is provisional until the live read of a real Microsoft alert (Brick 21
step 1); the fixture-based parsing tests come with it.
"""

import base64
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

from jobagent.adapters import ADAPTERS, build_source
from jobagent.adapters.email_alerts import (
    DKIM_FAIL,
    DKIM_MISSING,
    OK,
    SENDER_MISMATCH,
    AlertConfigError,
    AlertMessage,
    DescriptionUnavailableError,
    EmailAlertSource,
    aligned,
    clean_url,
    dkim_results,
    job_id_from_url,
    verify,
)
from jobagent.core.contracts import QueryLedger
from jobagent.core.models import Company, Platform, RawJob, SearchSpec, SourceConfig, Tier

SENDER = "alerts@careers.example.com"
HOST = "jobs.example.com"
NOW = datetime(2026, 12, 12, 6, 0, tzinfo=UTC)
GOOD_AUTH = "mx.google.com; dkim=pass header.i=@example.com header.s=s1 header.b=AbC; spf=pass"


def auth(result: str = "pass", domain: str = "example.com", server: str = "mx.google.com") -> str:
    return f"{server}; dkim={result} header.i=@{domain} header.s=s1 header.b=AbC; spf=pass smtp.mailfrom=x"


def alert_html(jobs: list[tuple[str, str]]) -> str:
    """An alert listing (job id, title) pairs. PROVISIONAL markup (see the module docstring)."""
    rows = "".join(
        f'<tr><td><a href="https://{HOST}/global/en/job/{job_id}/x?utm_source=alert&amp;uid=PERSONAL">'
        f"{title}</a></td></tr>"
        for job_id, title in jobs
    )
    footer = '<a href="https://example.com/unsubscribe?token=PERSONAL">Unsubscribe</a>'
    return f"<html><body><table>{rows}</table>{footer}</body></html>"


def message(
    gmail_id: str,
    jobs: list[tuple[str, str]],
    *,
    hours_ago: float = 1,
    sender: str = f"Example Careers <{SENDER}>",
    auth_headers: tuple[str, ...] = (GOOD_AUTH,),
) -> dict[str, Any]:
    html = base64.urlsafe_b64encode(alert_html(jobs).encode()).decode().rstrip("=")
    received = NOW - timedelta(hours=hours_ago)
    headers = [{"name": "Authentication-Results", "value": value} for value in auth_headers]
    headers += [{"name": "From", "value": sender}, {"name": "Subject", "value": "New jobs for you"}]
    return {
        "id": gmail_id,
        "internalDate": str(int(received.timestamp() * 1000)),
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": headers,
            "parts": [
                {"mimeType": "text/plain", "body": {"data": "aGk"}},
                {
                    "mimeType": "text/html",
                    "headers": [{"name": "Content-Type", "value": 'text/html; charset="utf-8"'}],
                    "body": {"data": html},
                },
            ],
        },
    }


class FakeInbox:
    """In-memory AlertInbox; records every call so tests can prove what was (not) read."""

    def __init__(self, *messages: dict[str, Any]) -> None:
        self.messages = {m["id"]: m for m in messages}
        self.queries: list[str] = []
        self.reads: list[tuple[str, bool]] = []

    def list_ids(self, query: str, limit: int) -> list[str]:
        self.queries.append(query)
        newest = sorted(self.messages.values(), key=lambda m: int(m["internalDate"]), reverse=True)
        return [m["id"] for m in newest][:limit]

    def get(self, message_id: str, *, headers_only: bool = False) -> dict[str, Any]:
        self.reads.append((message_id, headers_only))
        return self.messages[message_id]


class NoHttp:
    """Stands in for PoliteClient: any use at all fails the test."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"email alerts must never use HTTP (tried .{name})")


def company() -> Company:
    return Company(
        slug="examplecorp",
        name="Examplecorp",
        tier=Tier.T1,
        india_presence=True,
        europe_presence=True,
        us_transfer_path=False,
        sources=[config()],
    )


def config(**extra: Any) -> SourceConfig:
    return SourceConfig(
        platform=Platform.EMAIL_ALERT, tenant=SENDER, prefiltered=True, extra={"job_hosts": [HOST], **extra}
    )


def source(inbox: FakeInbox, **extra: Any) -> EmailAlertSource:
    return EmailAlertSource(company(), config(**extra), NoHttp(), inbox)  # type: ignore[arg-type]


SPEC = SearchSpec(keywords=[], countries=[], max_pages=1)


async def collect(jobs: AsyncIterator[RawJob]) -> list[RawJob]:
    return [job async for job in jobs]


def received(gmail_id: str, *, sender: str = SENDER, auth_results: str | None = GOOD_AUTH) -> AlertMessage:
    return AlertMessage(gmail_id, NOW, sender, auth_results, "")


# --- sender verification -----------------------------------------------------------------------


def test_exact_sender_and_gmail_dkim_pass_is_accepted() -> None:
    assert verify(received("1"), SENDER) == OK


def test_from_address_is_matched_exactly_and_case_insensitively() -> None:
    parsed = AlertMessage.from_api(message("1", [], sender=f'"Careers" <{SENDER.upper()}>'))
    assert verify(parsed, SENDER) == OK
    assert verify(received("1", sender="alerts@careers.example.com.evil.io"), SENDER) == SENDER_MISMATCH
    assert verify(received("1", sender="other@careers.example.com"), SENDER) == SENDER_MISMATCH


def test_dkim_fail_and_missing_header_are_rejected() -> None:
    assert verify(received("1", auth_results=auth("fail")), SENDER) == DKIM_FAIL
    assert verify(received("1", auth_results=auth("none")), SENDER) == DKIM_FAIL
    assert verify(received("1", auth_results=None), SENDER) == DKIM_MISSING
    no_dkim = received("1", auth_results="mx.google.com; spf=pass smtp.mailfrom=x")
    assert verify(no_dkim, SENDER) == DKIM_MISSING


def test_dkim_for_an_unrelated_domain_is_rejected() -> None:
    assert verify(received("1", auth_results=auth(domain="evil.io")), SENDER) == DKIM_FAIL


def test_only_gmails_own_header_counts() -> None:
    """A header not written by mx.google.com may come from the sender: it proves nothing."""
    assert verify(received("1", auth_results=auth(server="mail.evil.io")), SENDER) == DKIM_MISSING


def test_a_forged_pass_below_gmails_header_is_ignored() -> None:
    """Only the topmost header (added by Gmail on receipt) is read."""
    forged = message("1", [], auth_headers=(auth("fail"), auth("pass")))
    assert verify(AlertMessage.from_api(forged), SENDER) == DKIM_FAIL


def test_relaxed_alignment() -> None:
    from_domain = "careers.example.com"
    assert aligned("careers.example.com", from_domain)
    assert aligned("example.com", from_domain)  # parent domain signs
    assert aligned("mail.careers.example.com", from_domain)  # subdomain signs
    assert not aligned("com", from_domain)  # never a bare TLD
    assert not aligned("notexample.com", from_domain)  # suffix, but not at a dot
    assert not aligned("example.org", from_domain)


def test_dkim_domains_require_one_of_the_listed_domains() -> None:
    vendor = received("1", auth_results=auth(domain="mailvendor.net"))
    assert verify(vendor, SENDER) == DKIM_FAIL  # not aligned with the From domain
    assert verify(vendor, SENDER, frozenset({"mailvendor.net"})) == OK
    aligned_but_unlisted = received("1", auth_results=auth(domain="example.com"))
    assert verify(aligned_but_unlisted, SENDER, frozenset({"mailvendor.net"})) == DKIM_FAIL


def test_dkim_results_reads_d_or_i_and_ignores_comments() -> None:
    header = (
        "mx.google.com;\r\n dkim=pass (2048-bit key) header.d=Example.com. header.s=a;"
        " dkim=fail header.i=@x.example.com; dmarc=pass (p=REJECT) header.from=example.com"
    )
    assert dkim_results(header) == [("pass", "example.com"), ("fail", "x.example.com")]
    assert dkim_results(None) is None


# --- links -------------------------------------------------------------------------------------


def test_job_id_comes_from_the_url_path_on_an_allowed_host() -> None:
    hosts = frozenset({HOST})
    assert job_id_from_url(f"https://{HOST}/global/en/job/1797788/Software-Engineer?x=1", hosts) == "1797788"
    long_id = "1970393556753817"
    assert job_id_from_url(f"https://{HOST.upper()}/careers/job/{long_id}", hosts) == long_id
    assert job_id_from_url("https://evil.io/global/en/job/1797788", hosts) is None
    assert job_id_from_url(f"https://{HOST}/search?id=1797788", hosts) is None  # path only
    assert job_id_from_url(f"https://{HOST}/job/123", hosts) is None  # too short to be an id
    assert job_id_from_url(f"javascript://{HOST}/job/1797788", hosts) is None


def test_clean_url_drops_query_and_fragment() -> None:
    assert (
        clean_url(f"https://{HOST.upper()}/job/1797788/x?uid=PERSONAL#top") == f"https://{HOST}/job/1797788/x"
    )


# --- search ------------------------------------------------------------------------------------


async def test_jobs_come_out_newest_alert_first_with_ids_from_urls() -> None:
    inbox = FakeInbox(
        message("old", [("1111", "Backend Engineer")], hours_ago=30),
        message("new", [("2222", "Software Engineer II"), ("3333", "Platform Engineer")], hours_ago=2),
    )
    jobs = await collect(source(inbox).search(SPEC, set(), QueryLedger()))
    assert [j.source_job_id for j in jobs] == ["2222", "3333", "1111"]
    first = jobs[0]
    assert first.title == "Software Engineer II"
    assert first.company_slug == "examplecorp"
    assert str(first.url) == f"https://{HOST}/global/en/job/2222/x"  # no tracking query
    assert first.posted_at is None
    assert first.has_description is False
    assert first.description_text == ""


async def test_the_same_job_in_two_alerts_is_yielded_once() -> None:
    inbox = FakeInbox(
        message("india", [("2222", "Software Engineer II")], hours_ago=1),
        message("all", [("2222", "Software Engineer II"), ("4444", "AI Engineer")], hours_ago=2),
    )
    src = source(inbox)
    jobs = await collect(src.search(SPEC, set(), QueryLedger()))
    assert [j.source_job_id for j in jobs] == ["2222", "4444"]
    assert src.stats.duplicates == 1


async def test_links_on_other_hosts_and_without_an_id_are_ignored() -> None:
    inbox = FakeInbox(message("1", [("2222", "Software Engineer")]))
    src = source(inbox)
    jobs = await collect(src.search(SPEC, set(), QueryLedger()))
    assert [j.source_job_id for j in jobs] == ["2222"]  # the unsubscribe link is not a job


async def test_processed_messages_are_recorded_and_skipped_next_run() -> None:
    inbox = FakeInbox(message("a", [("1111", "Backend Engineer")]), message("b", [("2222", "AI Engineer")]))
    first = QueryLedger()
    await collect(source(inbox).search(SPEC, set(), first))
    saved = first.updated_backfilled()
    assert saved == {"msg:a", "msg:b"}

    inbox.reads.clear()
    inbox.messages["c"] = message("c", [("3333", "Platform Engineer")], hours_ago=0.5)
    jobs = await collect(source(inbox).search(SPEC, set(), QueryLedger(backfilled=saved)))
    assert [j.source_job_id for j in jobs] == ["3333"]
    assert inbox.reads == [("c", False)]  # a and b were not even read again


async def test_rejected_messages_are_counted_and_not_recorded() -> None:
    inbox = FakeInbox(
        message("good", [("1111", "Backend Engineer")]),
        message("spoof", [("6666", "Engineer")], sender="alerts@careers.example.com.evil.io"),
        message("unsigned", [("7777", "Engineer")], auth_headers=()),
    )
    src = source(inbox)
    ledger = QueryLedger()
    jobs = await collect(src.search(SPEC, set(), ledger))
    assert [j.source_job_id for j in jobs] == ["1111"]
    assert src.stats.rejected == {SENDER_MISMATCH: 1, DKIM_MISSING: 1}
    assert ledger.updated_backfilled() == {"msg:good"}  # rejected ones are re-checked next run


async def test_a_run_cut_short_does_not_record_the_message_it_was_reading() -> None:
    inbox = FakeInbox(message("a", [("1111", "Backend Engineer"), ("2222", "AI Engineer")]))
    ledger = QueryLedger()
    jobs = cast(AsyncGenerator[RawJob], source(inbox).search(SPEC, set(), ledger))  # an async generator
    assert (await anext(jobs)).source_job_id == "1111"
    await jobs.aclose()  # e.g. the crawl timeout cancels the search mid-message
    assert ledger.updated_backfilled() == set()  # re-read next run; 1111 is then already known


async def test_ids_that_left_the_window_are_retired() -> None:
    inbox = FakeInbox(message("a", [("1111", "Backend Engineer")]))
    ledger = QueryLedger(backfilled=frozenset({"msg:a", "msg:gone", "|IND|other-query"}))
    await collect(source(inbox).search(SPEC, set(), ledger))
    assert ledger.updated_backfilled() == {"msg:a", "|IND|other-query"}


async def test_at_most_max_messages_are_read_per_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jobagent.adapters.email_alerts.MAX_MESSAGES", 2)
    inbox = FakeInbox(*(message(f"m{i}", [(f"{1000 + i}", "Engineer")], hours_ago=i) for i in range(5)))
    jobs = await collect(source(inbox).search(SPEC, set(), QueryLedger()))
    assert [j.source_job_id for j in jobs] == ["1000", "1001"]  # the newest two


async def test_search_queries_the_sender_over_the_window() -> None:
    inbox = FakeInbox()
    assert await collect(source(inbox).search(SPEC, set(), QueryLedger())) == []
    assert inbox.queries == [f"from:{SENDER} newer_than:14d"]


async def test_get_details_never_fetches() -> None:
    with pytest.raises(DescriptionUnavailableError):
        await source(FakeInbox()).get_details("2222")  # NoHttp fails the test on any HTTP use


# --- health ------------------------------------------------------------------------------------


async def test_health_ok_with_a_verified_alert_in_the_gap_window() -> None:
    inbox = FakeInbox(message("a", [], hours_ago=20), message("spoof", [], sender="x@evil.io"))
    report = await source(inbox, alert_max_gap_days=3).health_check()
    assert report.ok
    assert report.job_count == 1
    assert report.error is None
    assert inbox.queries == [f"from:{SENDER} newer_than:3d"]
    assert all(headers_only for _, headers_only in inbox.reads)  # headers only, no bodies


async def test_health_fails_without_a_verified_alert() -> None:
    report = await source(FakeInbox(message("spoof", [], auth_headers=()))).health_check()
    assert not report.ok
    assert report.error == "no verified alert in 7 days"  # the default gap


# --- config ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {"job_hosts": []},
        {"job_hosts": "jobs.example.com"},
        {"job_hosts": [HOST], "dkim_domains": []},
        {"job_hosts": [HOST], "alert_max_gap_days": 0},
        {"job_hosts": [HOST], "alert_max_gap_days": 61},
        {"job_hosts": [HOST], "alert_max_gap_days": True},
        {"job_hosts": [HOST], "alert_max_gap_days": "7"},
    ],
)
def test_invalid_config_is_refused(extra: dict[str, Any]) -> None:
    bad = SourceConfig(platform=Platform.EMAIL_ALERT, tenant=SENDER, extra=extra)
    with pytest.raises(AlertConfigError):
        EmailAlertSource(company(), bad, NoHttp(), FakeInbox())  # type: ignore[arg-type]


def test_job_hosts_are_required() -> None:
    bare = SourceConfig(platform=Platform.EMAIL_ALERT, tenant=SENDER)
    with pytest.raises(AlertConfigError, match="job_hosts"):
        EmailAlertSource(company(), bare, NoHttp(), FakeInbox())  # type: ignore[arg-type]


def test_email_alert_is_registered() -> None:
    assert ADAPTERS[Platform.EMAIL_ALERT] is EmailAlertSource
    built = build_source(company(), config(), NoHttp())  # type: ignore[arg-type]
    assert isinstance(built, EmailAlertSource)
    assert built.full_listing is False
