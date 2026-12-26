"""Replies as Gmail API resources, and a fake inbox (no network). Invented addresses and text."""

import base64
from typing import Any

from jobagent.digest.gmail import MailError

ME = "private.person@example.com"
GOOD_AUTH = "mx.google.com; dkim=pass header.i=@example.com header.s=s1 header.b=AbC; spf=pass"


def _part(mime: str, text: str) -> dict[str, Any]:
    data = base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")
    return {"mimeType": mime, "body": {"data": data}}


def payload(text: str | None = None, html: str | None = None, **headers: str) -> dict[str, Any]:
    parts = [_part("text/plain", text)] if text is not None else []
    parts += [_part("text/html", html)] if html is not None else []
    named = [{"name": k.replace("_", "-"), "value": v} for k, v in headers.items()]
    return {"mimeType": "multipart/alternative", "headers": named, "parts": parts}


def reply(
    gmail_id: str,
    text: str | None = None,
    *,
    html: str | None = None,
    to: str | None = None,  # the Message-ID of the digest replied to
    sender: str = f"Me <{ME}>",
    auth: str | None = GOOD_AUTH,
    thread: str | None = None,
    **headers: str,
) -> dict[str, Any]:
    if auth is not None:
        headers = {"Authentication-Results": auth, **headers}
    if to is not None:
        headers["In-Reply-To"] = to
    found = payload(text, html, From=sender, **headers)
    return {"id": gmail_id, "threadId": thread or gmail_id, "internalDate": "0", "payload": found}


class FakeInbox:
    """Messages oldest first; listed newest first, like Gmail. `broken` ids raise when read."""

    def __init__(self, *messages: dict[str, Any], fail: bool = False) -> None:
        self.messages = list(messages)
        self.fail = fail
        self.broken: set[str] = set()
        self.queries: list[str] = []
        self.read: list[str] = []

    def list_ids(self, query: str, limit: int) -> list[str]:
        self.queries.append(query)
        if self.fail:
            raise MailError("Gmail search failed: HTTP 503")
        return [m["id"] for m in reversed(self.messages)][:limit]

    def get(self, message_id: str, *, headers_only: bool = False) -> dict[str, Any]:
        self.read.append(message_id)
        if message_id in self.broken:
            raise MailError("Gmail read failed: HTTP 500")
        return next(m for m in self.messages if m["id"] == message_id)
