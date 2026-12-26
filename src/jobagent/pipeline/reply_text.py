"""The lines I wrote in a reply, without the quoted digest and the signature. Pure.

text/plain when the message has it, else the HTML (phones may send only that). In HTML the quote and the
signature are found by their markup (Gmail, Apple Mail, Outlook). Then, in both, the text ends at the first
quoted line, "On <date> ... wrote:", forwarded-message header or signature marker. What stands below a
quote is never read: an old command in there must not be applied again.
"""

import re
import unicodedata
from collections.abc import Mapping
from typing import Any

from selectolax.lexbor import LexborHTMLParser

from jobagent.adapters.email_alerts import body_text

ATTRIBUTION_LINES = 3  # "On Fri, 26 Dec 2026 at 06:49, Bot <bot@...> wrote:" wraps over up to this many
QUOTES = (
    ".gmail_quote, .gmail_quote_container, .gmail_extra, blockquote, "
    "#divRplyFwdMsg, #appendonsend, #mail-editor-reference-message-container"
)
SIGNATURES = (
    ".gmail_signature, [data-smartmail=gmail_signature], #AppleMailSignature, #ms-outlook-mobile-signature"
)
_NEWLINE = "\ue000"  # private-use characters: they survive the HTML round trip
_QUOTE = "\ue001"
_BREAKS = re.compile(r"<br\b[^>]*>|</?(?:div|p|li|ul|ol|tr|table|h[1-6]|pre)\b[^>]*>", re.IGNORECASE)
_INVISIBLE = re.compile("[\u200b-\u200f\u2060\ufeff\u00ad]")
_END = re.compile(
    r"^(?:>"  # a quoted line
    r"|--$|__{7,}$"  # signature marker, Outlook's rule
    r"|-{2,}\s*(?:original message|forwarded message)"
    r"|begin forwarded message"
    r"|from:\s"
    r"|(?:sent from|sent via|get outlook for)\b)",
    re.IGNORECASE,
)
_ATTRIBUTION = re.compile(r"^on\b.*\d.*\bwrote:$", re.IGNORECASE)


def new_lines(payload: Mapping[str, Any]) -> list[str]:
    """The non-blank lines I wrote, each with single spaces, from a Gmail API payload."""
    text = body_text(payload, "text/plain")
    if not text.strip():
        text = _from_html(body_text(payload, "text/html"))
    lines = [_clean(line) for line in text.splitlines()]
    out: list[str] = []
    for i, line in enumerate(lines):
        if _END.match(line) or _starts_attribution(lines, i):
            break
        if line:
            out.append(line)
    return out


def _starts_attribution(lines: list[str], start: int) -> bool:
    """Whether "On <date> ... wrote:" starts here, on this line or wrapped over the next ones."""
    joined = ""
    for line in lines[start : start + ATTRIBUTION_LINES]:
        if not line:
            return False
        joined = f"{joined} {line}".strip()
        if _ATTRIBUTION.match(joined):
            # "On it." above commands: the attribution is the last line that starts with "On"
            rest = lines[start + 1 : start + ATTRIBUTION_LINES]
            return not any(_starts_attribution(lines, start + 1 + i) for i in range(len(rest)))
    return False


def _clean(line: str) -> str:
    return " ".join(_INVISIBLE.sub("", unicodedata.normalize("NFKC", line)).split())


def _from_html(html: str) -> str:
    if not html:
        return ""
    tree = LexborHTMLParser(html)
    for selector, replacement in (("style, script, title", ""), (SIGNATURES, ""), (QUOTES, _QUOTE)):
        while (node := tree.css_first(selector)) is not None:  # one at a time: matches can be nested
            node.replace_with(replacement)
    marked = _BREAKS.sub(_NEWLINE, " ".join((tree.html or "").split()))
    root = LexborHTMLParser(marked).body
    text = root.text(deep=True) if root is not None else ""
    return text.replace(_QUOTE, "\n>\n").replace(_NEWLINE, "\n")
