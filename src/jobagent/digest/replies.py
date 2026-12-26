"""The block that opens the next digest: what happened to my reply commands (HLD §8). Reads the DB only.

Every reply no digest has carried yet (db/commands.unreported), errors first: only they need me. The typed
line is my own text and names come from YC: the templates escape both. Nothing here logs.
"""

from sqlalchemy.orm import Session

from jobagent.db import commands
from jobagent.digest.select import ReplyBlock, ReplyLine


def reply_block(session: Session) -> ReplyBlock:
    rows = commands.unreported(session)
    lines: list[ReplyLine] = []
    for row in rows:
        if row.error is not None:
            lines.append(ReplyLine(ok=False, text=row.error))
            continue
        parsed = row.parsed_json or {}
        for result in parsed.get("results", []):
            ok = bool(result["ok"])
            email = None if ok else parsed.get("digest")
            closes = ok and result["verb"] in ("skip", "snooze")
            lines.append(
                ReplyLine(ok=ok, text=result["text"], typed=result["line"], closes=closes, email=email)
            )
    lines.sort(key=lambda line: line.ok)  # stable: my order within each half
    return ReplyBlock(tuple(lines), tuple(row.id for row in rows))
