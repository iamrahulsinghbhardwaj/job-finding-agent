"""Render a Digest to email-safe HTML (templates/digest.html.j2).

Email-safe: inline CSS only, tables for layout, a 600px column that shrinks on phones, no images
or external CSS. Autoescape is on: titles and reasons are untrusted text. Links come from source
data (DigestLine.url), never from the LLM.
"""

import re
from pathlib import Path

from jinja2 import Environment, PackageLoader, StrictUndefined
from markupsafe import Markup, escape

from jobagent.digest.select import CompanyLine, Digest, DigestLine, ReplyBlock, RoleNews, Section

OUT_PATH = Path("out/digest.html")  # gitignored
CLIP_BYTES = 100 * 1024  # Gmail hides the rest of an email over about 102 KB
CLIP_NOTE = 'This email is long: Gmail may cut it off. Tap "View entire message" at the end to see it all.'
COMMAND_HINT = "Reply: draft N (saved, drafting not built yet) / skip N reason / snooze N"
CLOSED_NOTE = "Closed: not in Hot signals or Take your shot until then. New jobs there still show."
REPLY_FIX = "Numbers belong to the email you replied to: send a fix as a reply to that same email."
BADGE_COLORS = {"High": "#15803d", "Medium": "#b45309", "Low": "#71717a"}

_ENV = Environment(
    loader=PackageLoader("jobagent.digest", "templates"),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)


_ADDRESS = re.compile(r"(https://\S+)")


def link_addresses(text: str) -> Markup:
    """Our own warning text, escaped, with its full https:// addresses tappable (a bare "example.com" in a
    sentence stays text)."""
    parts = _ADDRESS.split(text)  # odd parts are the addresses
    return Markup("").join(
        Markup('<a href="{0}" style="color:#92400e;">{0}</a>').format(part) if i % 2 else escape(part)
        for i, part in enumerate(parts)
    )


_ENV.filters["link_addresses"] = link_addresses


def badge_color(fit: str) -> str:
    return BADGE_COLORS.get(fit, BADGE_COLORS["Low"])


def days_text(days: int | None) -> str:
    if days is None:
        return "posted date n/a"
    if days == 0:
        return "today"
    return "1 day ago" if days == 1 else f"{days} days ago"


def _tags(line: DigestLine) -> str:
    return (" [rule score]" if line.rule else "") + (" [ranked on title only]" if line.title_only else "")


def place_text(line: DigestLine) -> str:
    """Location, its tag and (startup lines) the visa label: "Bengaluru, IN | Visa: India-based"."""
    text = line.location + (f" [{line.tag}]" if line.tag else "")
    return text + (f" | Visa: {line.visa}" if line.visa else "")


def render_text(digest: Digest) -> str:
    """The plain-text part of the email: the same lines, no reasons for compact rows."""
    out = [digest.subject, f"Job digest, {digest.today:%a %d %b %Y}"]
    out += [digest.waiting_text] if digest.waiting_text else []
    out.append("")
    out += _replies_text(digest.replies)
    out += [f"Warning: {warning}" for warning in digest.warnings]
    if digest.warnings:
        out.append("")
    for name, block in digest.blocks:
        if isinstance(block, Section):
            out += _section_text(block)
            continue
        out += [f"{name} ({len(block)})", "=" * len(name)]
        if digest.commands:
            out.append(COMMAND_HINT)
        for number, company in block:
            out += _company_text(number, company)
    if any(s.stars for s in digest.sections):
        out.append("* company with a US transfer path")
    if digest.sections:
        out.append("Scores: 75+ High, 50-74 Medium. Links come from the job boards.")
    if digest.footer:
        out.append(digest.footer)
    return "\n".join(out) + "\n"


def _replies_text(block: ReplyBlock) -> list[str]:
    if not block.lines:
        return []
    out = [block.title, "=" * len(block.title)]
    for line in block.lines:
        where = f" ({line.email})" if line.email else ""
        typed = f"{line.typed}{where}: " if line.typed else ""
        out.append(f"{'Done' if line.ok else 'NOT applied'} - {typed}{line.text}")
    notes = [CLOSED_NOTE] * block.closes + [REPLY_FIX] * block.fixable
    return [*out, *notes, ""]


def _section_text(section: Section) -> list[str]:
    out = [f"{section.name} ({section.count})", "=" * len(section.name)]
    for line in section.full:
        star = "* " if line.star else ""
        out += [
            f"{line.score} {line.fit}{_tags(line)}  {star}{line.company} - {line.title}",
            f"    {place_text(line)} | {line.yoe}{f' | {line.pay}' if line.pay else ''}"
            f" | {days_text(line.days_posted)} | {line.code}",
            f"    {line.reason}",
            f"    {line.url}",
            "",
        ]
    if section.compact:
        out.append(f"More Medium matches ({len(section.compact)}):")
        out += [
            f"  {line.score}{_tags(line)}  {'* ' if line.star else ''}"
            f"{line.company} - {line.title} | {place_text(line)} | {line.code} | {line.url}"
            for line in section.compact
        ]
        out.append("")
    return out


def _company_text(number: int, line: CompanyLine) -> list[str]:
    links = [f"{name}: {url}" for name, url in (("YC", line.yc_url), ("Website", line.website)) if url]
    parts = [
        line.facts,
        line.one_liner,
        *(_news_text(role) for role in line.news),
        f"+{line.more_news} more" if line.more_news else None,
        line.signal and f"Signal: {line.signal}",
        line.why_you and f"Why you: {line.why_you}",
        line.angle and f"Angle: {line.angle}",
        " | ".join(links),
    ]
    return [f"{number}. {line.name}", *(f"    {part}" for part in parts if part), ""]


def _news_text(role: RoleNews) -> str:
    link = f" | Link: {role.url}" if role.url else ""
    return f"{role.news}: {role.title} | {role.location} | Visa: {role.visa} | {role.code}{link}"


def render_digest(digest: Digest) -> str:
    """The HTML part; over CLIP_BYTES it says at the top that Gmail may cut it off."""
    html = _render_html(digest, clip_note=None)
    return html if len(html.encode()) <= CLIP_BYTES else _render_html(digest, clip_note=CLIP_NOTE)


def _render_html(digest: Digest, *, clip_note: str | None) -> str:
    return _ENV.get_template("digest.html.j2").render(
        digest=digest,
        badge_color=badge_color,
        days_text=days_text,
        clip_note=clip_note,
        command_hint=COMMAND_HINT if digest.commands else None,
        reply_fix=REPLY_FIX,
        closed_note=CLOSED_NOTE,
    )


def write_digest(digest: Digest, path: Path = OUT_PATH) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_digest(digest), encoding="utf-8")
    return path
