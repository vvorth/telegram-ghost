"""Catching up after downtime: turn the alerts that would have fired while the bot was
down into one summary alert, instead of a burst of pages for old messages."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, tzinfo

from .config import Level
from .notifiers import Alert

MAX_LINES = 15


@dataclass(frozen=True)
class MissedHit:
    date: datetime  # when the message arrived
    alert: Alert  # the alert it would have sent then (level already adjusted for disarm)
    notifiers: list[str] | None  # the rule's notifiers; None = all


def summary_level(hits: list[MissedHit]) -> Level:
    return "wake" if any(h.alert.level == "wake" for h in hits) else "notify"


def summary_notifiers(hits: list[MissedHit]) -> list[str] | None:
    """Every notifier any of the rules would have used; None (= all) if any rule uses all."""
    if any(h.notifiers is None for h in hits):
        return None
    return sorted({n for h in hits for n in h.notifiers or []})


def build_summary(hits: list[MissedHit], down_since: datetime | None, now: datetime, tz: tzinfo,
                  truncated: list[str] | None = None) -> Alert:
    hits = sorted(hits, key=lambda h: h.date)
    multi_day = (now - hits[0].date).days >= 1 or (down_since is not None and (now - down_since).days >= 1)
    fmt = "%m-%d %H:%M" if multi_day else "%H:%M"
    when = (f"down {down_since.astimezone(tz):{fmt}}–{now.astimezone(tz):{fmt}}" if down_since
            else f"restarted at {now.astimezone(tz):{fmt}}")
    lines = [f"telegram-ghost was {when}. These would have alerted:"]
    for h in hits[:MAX_LINES]:
        text = " ".join(h.alert.body.split())
        mark = "⏰ " if h.alert.level == "wake" else ""
        lines.append(f"• {mark}{h.date.astimezone(tz):{fmt}} {h.alert.title}: {text[:120]}")
    if len(hits) > MAX_LINES:
        lines.append(f"…and {len(hits) - MAX_LINES} more")
    for chat in truncated or []:
        lines.append(f"⚠️ {chat}: too many missed messages, only the newest were checked")
    n = len(hits)
    return Alert(
        title=f"Missed {n} alert{'s' if n != 1 else ''} while down",
        body="\n".join(lines),
        level=summary_level(hits),
        url=hits[0].alert.url,
    )
