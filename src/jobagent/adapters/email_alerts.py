"""Job-alert emails (HLD §5): a company's own job-alert emails, read from the bot Gmail inbox.

For careers sites that block plain HTTP (Microsoft, Brick 8): we subscribe the bot address to the
company's alerts and read what arrives. Nothing is ever fetched from the company's site.

Config (companies.yaml):
- tenant: the sender address the alerts come from (matched exactly, case-insensitive).
- extra.job_hosts: hosts a job link must be on (list, required). Other links are ignored, so a
  forged or odd email cannot add jobs pointing elsewhere.
- extra.dkim_domains: optional list. If set, DKIM must pass for one of these domains (for a
  sender that signs with its email vendor's domain); if unset, the DKIM domain must align with the
  From domain (equal, or one a parent of the other).
- extra.alert_max_gap_days: health_check fails when no verified alert arrived within this many
  days (default 7): the subscription may have lapsed.

search():
- Lists the inbox for `from:<tenant> newer_than:WINDOW_DAYS d`, skips messages already processed,
  reads at most MAX_MESSAGES new ones, newest first.
- A message is used only if its From address is exactly the tenant AND Gmail's own
  Authentication-Results header (the topmost, authserv-id mx.google.com; a sender can write a fake
  one lower down) shows dkim=pass for an accepted domain. Rejected messages are counted by reason
  and NOT marked processed, so a temporary DKIM failure is re-checked next run.
- Processed messages are tracked in the QueryLedger as keys "msg:<gmail id>": recorded only after
  all of a message's jobs were yielded, so a run cut short re-reads it. Ids that left the search
  window are retired (they cannot come back), keeping the stored set small.
- Jobs: source_job_id is the numeric job id in the job URL's path; the stored URL drops the query
  string (tracking parameters). The same job in two alerts is yielded once per run; across runs
  the store's upsert already treats it as known.
- Alerts carry no description: has_description=False, and get_details raises
  DescriptionUnavailableError without fetching anything (the ranker then ranks on title and location).
- Not a full listing: an alert lists new jobs only, so a job missing from it has not gone.

Logs carry counts only: never addresses, subjects, titles, links or any email content.
"""

import asyncio
import base64
import binascii
import logging
import re
from collections import Counter
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parseaddr
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

from selectolax.lexbor import LexborHTMLParser

from jobagent.adapters.common import schema_hash
from jobagent.core.contracts import QueryLedger
from jobagent.core.http import PoliteClient
from jobagent.core.models import Company, HealthReport, JobDetail, RawJob, SearchSpec, SourceConfig

log = logging.getLogger(__name__)

WINDOW_DAYS = 14  # how far back search() looks for unprocessed alerts
MAX_MESSAGES = 20  # new alerts read per run (5 daily alerts leave plenty of room)
LIST_LIMIT = 200  # message ids listed per search
DEFAULT_MAX_GAP_DAYS = 7
KEY_PREFIX = "msg:"
GMAIL_AUTHSERV_ID = "mx.google.com"

OK = "ok"
SENDER_MISMATCH = "sender_mismatch"
DKIM_MISSING = "dkim_missing"
DKIM_FAIL = "dkim_fail"

_COMMENT = re.compile(r"\([^()]*\)")
_DIGITS = re.compile(r"\d{4,}")
_SPACE = re.compile(r"\s+")


class AlertConfigError(ValueError):
    """The source's extra settings are invalid. Message is safe to log (names only)."""


class DescriptionUnavailableError(LookupError):
    """Alert emails carry no description, and this source never fetches job pages."""


class AlertInbox(Protocol):
    def list_ids(self, query: str, limit: int) -> list[str]:
        """Gmail ids of messages matching a Gmail search query, newest first, at most `limit`."""
        ...

    def get(self, message_id: str, *, headers_only: bool = False) -> dict[str, Any]:
        """One message as a Gmail API resource (headers only: From and Authentication-Results)."""
        ...


class GmailAlertInbox:
    """AlertInbox over the Gmail API for the bot account (gmail.readonly, already granted)."""

    def __init__(self, service: Any) -> None:
        self._messages = service.users().messages()

    @classmethod
    def from_settings(cls) -> "GmailAlertInbox":
        from jobagent.core.settings import Settings
        from jobagent.digest.gmail import gmail_service

        return cls(gmail_service(Settings()))

    def list_ids(self, query: str, limit: int) -> list[str]:
        from jobagent.digest.gmail import execute

        ids: list[str] = []
        page: str | None = None
        while len(ids) < limit:
            request = self._messages.list(
                userId="me", q=query, maxResults=min(100, limit - len(ids)), pageToken=page
            )
            found = execute(request, "search")
            ids += [str(item["id"]) for item in found.get("messages") or []]
            page = found.get("nextPageToken")
            if not page:
                break
        return ids[:limit]

    def get(self, message_id: str, *, headers_only: bool = False) -> dict[str, Any]:
        from jobagent.digest.gmail import execute

        if headers_only:
            request = self._messages.get(
                userId="me",
                id=message_id,
                format="metadata",
                metadataHeaders=["From", "Authentication-Results"],
            )
        else:
            request = self._messages.get(userId="me", id=message_id, format="full")
        return execute(request, "read")


# --- one message -------------------------------------------------------------------------------


@dataclass(frozen=True)
class AlertMessage:
    gmail_id: str
    received_at: datetime
    sender: str  # the From address, lower-cased
    auth_results: str | None  # the topmost Authentication-Results header (Gmail's own), if any
    html: str  # "" for a headers-only read

    @classmethod
    def from_api(cls, resource: Mapping[str, Any]) -> "AlertMessage":
        payload: Mapping[str, Any] = resource.get("payload") or {}
        headers: Sequence[Mapping[str, str]] = payload.get("headers") or []
        sender = parseaddr(header_value(headers, "From") or "")[1].strip().lower()
        millis = int(resource.get("internalDate") or 0)
        return cls(
            gmail_id=str(resource["id"]),
            received_at=datetime.fromtimestamp(millis / 1000, tz=UTC),
            sender=sender,
            auth_results=header_value(headers, "Authentication-Results"),
            html=body_text(payload, "text/html"),
        )


def header_value(headers: Sequence[Mapping[str, str]], name: str) -> str | None:
    """The FIRST (topmost) header with this name: the one added last, by the receiving server."""
    for header in headers:
        if header.get("name", "").lower() == name.lower():
            return header.get("value", "")
    return None


def body_text(part: Mapping[str, Any], mime_type: str) -> str:
    """The first part of this type ("text/html", "text/plain"), decoded; "" when there is none."""
    if part.get("mimeType") == mime_type:
        data = (part.get("body") or {}).get("data")
        if data:
            try:
                raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
            except (binascii.Error, ValueError):
                return ""
            return raw.decode(_charset(part), errors="replace")
    for child in part.get("parts") or []:
        text = body_text(child, mime_type)
        if text:
            return text
    return ""


def _charset(part: Mapping[str, Any]) -> str:
    content_type = header_value(part.get("headers") or [], "Content-Type") or ""
    match = re.search(r'charset="?([\w.-]+)"?', content_type, re.IGNORECASE)
    charset = match.group(1) if match else "utf-8"
    try:
        "".encode(charset)
    except LookupError:
        return "utf-8"
    return charset


# --- sender verification -----------------------------------------------------------------------


def verify(message: AlertMessage, sender: str, dkim_domains: AbstractSet[str] = frozenset()) -> str:
    """OK, or why the message is rejected: SENDER_MISMATCH, DKIM_MISSING or DKIM_FAIL."""
    if message.sender != sender.lower():
        return SENDER_MISMATCH
    results = dkim_results(message.auth_results)
    if results is None or not results:
        return DKIM_MISSING
    passed = {domain for result, domain in results if result == "pass" and domain}
    from_domain = sender.lower().rpartition("@")[2]
    if dkim_domains:
        ok = bool(passed & {d.lower() for d in dkim_domains})
    else:
        ok = any(aligned(domain, from_domain) for domain in passed)
    return OK if ok else DKIM_FAIL


def dkim_results(auth_results: str | None) -> list[tuple[str, str]] | None:
    """[(result, signing domain)] for each dkim= entry of a header written by Gmail.

    None when there is no header, or it was not written by Gmail (authserv-id is not mx.google.com):
    such a header may come from the sender and proves nothing.
    """
    if not auth_results:
        return None
    parts = _COMMENT.sub(" ", auth_results).split(";")
    authserv = parts[0].split()
    if not authserv or authserv[0].lower() != GMAIL_AUTHSERV_ID:
        return None
    results: list[tuple[str, str]] = []
    for part in parts[1:]:
        tokens = part.split()
        if not tokens or not tokens[0].lower().startswith("dkim="):
            continue
        result = tokens[0].split("=", 1)[1].lower()
        props = dict(token.split("=", 1) for token in tokens[1:] if "=" in token)
        domain = props.get("header.d") or props.get("header.i", "").rpartition("@")[2]
        results.append((result, domain.lower().strip(".")))
    return results


def aligned(signing_domain: str, from_domain: str) -> bool:
    """Relaxed alignment: the same domain, or one is a parent of the other (never a bare TLD)."""
    if "." not in signing_domain or "." not in from_domain:
        return False
    return (
        signing_domain == from_domain
        or from_domain.endswith("." + signing_domain)
        or signing_domain.endswith("." + from_domain)
    )


# --- jobs in a message -------------------------------------------------------------------------


@dataclass(frozen=True)
class AlertJob:
    job_id: str
    title: str
    location: str
    url: str  # without query string or fragment


def job_id_from_url(url: str, hosts: AbstractSet[str]) -> str | None:
    """The job id: the first all-digit path segment (4+ digits) of a link on an allowed host."""
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or (parts.hostname or "").lower() not in hosts:
        return None
    for segment in parts.path.split("/"):
        if _DIGITS.fullmatch(segment):
            return segment
    return None


def clean_url(url: str) -> str:
    """The link without query string or fragment (tracking parameters, possibly personal)."""
    parts = urlsplit(url.strip())
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path, "", ""))


def parse_jobs(html: str, hosts: AbstractSet[str]) -> tuple[list[AlertJob], int]:
    """(jobs listed in one alert, in order, one per job id; links on allowed hosts with no id)."""
    jobs: dict[str, AlertJob] = {}
    no_id = 0
    for job_id, url, title, location in _listed_jobs(LexborHTMLParser(html), hosts):
        if job_id is None:
            no_id += 1
            continue
        if job_id not in jobs and title:
            jobs[job_id] = AlertJob(job_id, title, location, clean_url(url))
    return list(jobs.values()), no_id


def _listed_jobs(
    tree: LexborHTMLParser, hosts: AbstractSet[str]
) -> Iterator[tuple[str | None, str, str, str]]:
    """(job id, url, title, location) per job link in the alert.

    PROVISIONAL until the live read shows Microsoft's layout: title is the link text and location
    is not read yet. Only links on allowed hosts are considered.
    """
    for anchor in tree.css("a[href]"):
        href = anchor.attributes.get("href") or ""
        if (urlsplit(href.strip()).hostname or "").lower() not in hosts:
            continue
        title = _SPACE.sub(" ", anchor.text(deep=True)).strip()
        yield job_id_from_url(href, hosts), href, title, ""


# --- the source --------------------------------------------------------------------------------


@dataclass
class AlertStats:
    """Counts only (safe for public logs)."""

    listed: int = 0
    new: int = 0
    rejected: Counter[str] = field(default_factory=Counter)
    jobs: int = 0
    duplicates: int = 0
    links_without_id: int = 0


class EmailAlertSource:
    full_listing = False

    def __init__(
        self, company: Company, source: SourceConfig, http: PoliteClient, inbox: AlertInbox | None = None
    ) -> None:
        self._company = company
        self._sender = source.tenant.strip().lower()
        self._hosts = _host_set(source.extra.get("job_hosts"), "job_hosts", required=True)
        self._dkim_domains = _host_set(source.extra.get("dkim_domains"), "dkim_domains", required=False)
        self._max_gap_days = _max_gap_days(source.extra.get("alert_max_gap_days", DEFAULT_MAX_GAP_DAYS))
        self._inbox = inbox  # built on first use, so a missing Gmail setting fails this source only
        self.stats = AlertStats()

    def _get_inbox(self) -> AlertInbox:
        if self._inbox is None:
            self._inbox = GmailAlertInbox.from_settings()
        return self._inbox

    def _query(self, days: int) -> str:
        return f"from:{self._sender} newer_than:{days}d"

    async def search(
        self, spec: SearchSpec, known_job_ids: AbstractSet[str], ledger: QueryLedger | None = None
    ) -> AsyncIterator[RawJob]:
        inbox = self._get_inbox()
        ids = await asyncio.to_thread(inbox.list_ids, self._query(WINDOW_DAYS), LIST_LIMIT)
        self.stats.listed = len(ids)
        done = ledger.backfilled if ledger is not None else frozenset[str]()
        if ledger is not None:
            in_window = {_key(gmail_id) for gmail_id in ids}
            ledger.retired |= {key for key in done if key.startswith(KEY_PREFIX) and key not in in_window}
        todo = [gmail_id for gmail_id in ids if _key(gmail_id) not in done][:MAX_MESSAGES]
        messages = [AlertMessage.from_api(await asyncio.to_thread(inbox.get, gmail_id)) for gmail_id in todo]
        messages.sort(key=lambda m: (m.received_at, m.gmail_id), reverse=True)  # newest first
        self.stats.new = len(messages)

        seen: set[str] = set()
        try:
            for message in messages:
                reason = verify(message, self._sender, self._dkim_domains)
                if reason != OK:
                    self.stats.rejected[reason] += 1
                    continue
                key = _key(message.gmail_id)
                if ledger is not None:
                    ledger.started.add(key)
                jobs, no_id = parse_jobs(message.html, self._hosts)
                self.stats.links_without_id += no_id
                for job in jobs:
                    if job.job_id in seen:
                        self.stats.duplicates += 1
                        continue
                    seen.add(job.job_id)
                    self.stats.jobs += 1
                    yield self._raw(job, message)
                if ledger is not None:
                    ledger.full_pass.add(key)
                    ledger.finished.add(key)
        finally:
            self._log()

    def _raw(self, job: AlertJob, message: AlertMessage) -> RawJob:
        return RawJob.model_validate(
            {
                "source_job_id": job.job_id,
                "company_slug": self._company.slug,
                "title": job.title,
                "location_raw": job.location,
                "url": job.url,
                "posted_at": None,  # the alert's arrival is not the posting date
                "raw": {"alert_received_at": message.received_at.isoformat(), "location": job.location},
                "has_description": False,
            }
        )

    def _log(self) -> None:
        s = self.stats
        log.info(
            "%s alerts: %d listed, %d new, %d rejected %s, %d jobs, %d duplicates, %d links without id",
            self._company.slug,
            s.listed,
            s.new,
            sum(s.rejected.values()),
            dict(sorted(s.rejected.items())),
            s.jobs,
            s.duplicates,
            s.links_without_id,
        )

    async def get_details(self, job_id: str) -> JobDetail:
        raise DescriptionUnavailableError("job-alert emails carry no description; job pages are not fetched")

    async def health_check(self) -> HealthReport:
        """ok when at least one verified alert arrived within alert_max_gap_days."""
        inbox = self._get_inbox()
        ids = await asyncio.to_thread(inbox.list_ids, self._query(self._max_gap_days), MAX_MESSAGES)
        verified = 0
        for gmail_id in ids:
            resource = await asyncio.to_thread(inbox.get, gmail_id, headers_only=True)
            if verify(AlertMessage.from_api(resource), self._sender, self._dkim_domains) == OK:
                verified += 1
        error = None if verified else f"no verified alert in {self._max_gap_days} days"
        shape = schema_hash({"from": 1, "authentication_results": 1, "html": 1})
        return HealthReport(ok=verified > 0, job_count=verified, schema_hash=shape, error=error)


def _key(gmail_id: str) -> str:
    return f"{KEY_PREFIX}{gmail_id}"


def _host_set(value: object, name: str, *, required: bool) -> frozenset[str]:
    if value is None and not required:
        return frozenset()
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and v.strip() for v in value):
        raise AlertConfigError(f"extra.{name} must be a non-empty list of domain names")
    return frozenset(v.strip().lower() for v in value)


def _max_gap_days(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 60:
        raise AlertConfigError("extra.alert_max_gap_days must be a whole number from 1 to 60")
    return value
