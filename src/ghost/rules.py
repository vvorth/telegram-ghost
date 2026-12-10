"""Pure rule-matching logic (no Telegram I/O) so it can be unit-tested."""

from __future__ import annotations

import re
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo

from .config import ActiveHours, Level, RuleConfig

FOREVER = datetime.max.replace(tzinfo=UTC)  # "until re-armed"

_DURATION_RE = re.compile(r"^(\d+)\s*([smhd]?)$", re.I)
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "": 60}


def parse_duration(spec: str) -> timedelta:
    """'90s', '30m', '2h', '1d'; a bare number means minutes."""
    m = _DURATION_RE.match(spec.strip())
    if not m:
        raise ValueError(f"bad duration {spec!r} (use e.g. 30m, 2h, 1d)")
    return timedelta(seconds=int(m.group(1)) * _UNITS[m.group(2).lower()])


@dataclass(frozen=True)
class MessageView:
    chat_id: int
    msg_id: int
    text: str
    sender_id: int | None
    date: datetime
    outgoing: bool = False
    mentioned: bool = False
    grouped_id: int | None = None
    topic_id: int | None = None  # forum topic (1 = General); None outside forum groups


@dataclass
class CompiledRule:
    cfg: RuleConfig
    chat_ids: frozenset[int]
    user_ids: frozenset[int] = frozenset()
    exclude_user_ids: frozenset[int] = frozenset()
    topics: frozenset[tuple[int, int]] = frozenset()  # (chat_id, topic_id)
    exclude_topics: frozenset[tuple[int, int]] = frozenset()
    last_fired: datetime | None = None
    fired_groups: OrderedDict[tuple[int, int], None] = field(default_factory=OrderedDict)

    def __post_init__(self) -> None:
        m = self.cfg.match
        self._keywords = [k.casefold() for k in m.keywords]
        self._regex = re.compile(m.regex, re.IGNORECASE | re.DOTALL) if m.regex else None
        self._exclude_keywords = [k.casefold() for k in m.exclude_keywords]
        self._exclude_regex = re.compile(m.exclude_regex, re.IGNORECASE | re.DOTALL) if m.exclude_regex else None
        self._hours = ActiveHours.parse(self.cfg.active_hours) if self.cfg.active_hours else None

    @property
    def name(self) -> str:
        return self.cfg.name

    def matches(self, msg: MessageView) -> bool:
        m = self.cfg.match
        if msg.chat_id not in self.chat_ids:
            return False
        if msg.outgoing and not m.include_outgoing:
            return False
        if self.user_ids and msg.sender_id not in self.user_ids:
            return False
        if msg.sender_id in self.exclude_user_ids:
            return False
        if msg.topic_id is not None:  # topic filters only apply inside forum groups
            key = (msg.chat_id, msg.topic_id)
            if key in self.exclude_topics or (self.topics and key not in self.topics):
                return False
        if m.mentions_me and not msg.mentioned:
            return False
        folded = msg.text.casefold()
        if any(k in folded for k in self._exclude_keywords):
            return False
        if self._exclude_regex and self._exclude_regex.search(msg.text):
            return False
        if self._keywords or self._regex:
            hit = any(k in folded for k in self._keywords) or bool(self._regex and self._regex.search(msg.text))
            if not hit:
                return False
        return True

    def active_at(self, now: datetime, tz: tzinfo) -> bool:
        return self._hours is None or self._hours.contains(now.astimezone(tz).time().replace(tzinfo=None))


class _LRUSet:
    def __init__(self, size: int) -> None:
        self.size = size
        self._d: OrderedDict[object, None] = OrderedDict()

    def add(self, key: object) -> bool:
        """Add key; return False if it was already present."""
        if key in self._d:
            return False
        self._d[key] = None
        if len(self._d) > self.size:
            self._d.popitem(last=False)
        return True


class Engine:
    """Decides which rules fire for a message. Deduplicates messages seen via both the
    update stream and the poller, and applies pause, max age, active hours, cooldown
    and album (grouped media) suppression.

    Paging (wake-level alerts) can be disarmed: wake rules still fire but are
    delivered as notify, so nothing overrides Do Not Disturb or places calls."""

    def __init__(self, rules: list[CompiledRule], tz: tzinfo, max_age: int = 900) -> None:
        self.rules = rules
        self.tz = tz
        self.max_age = max_age
        self.paused_until: datetime | None = None
        self.disarmed_until: datetime | None = None  # FOREVER = until re-armed
        self._seen = _LRUSet(10_000)

    def paging_armed(self, now: datetime) -> bool:
        return self.disarmed_until is None or now >= self.disarmed_until

    def effective_level(self, level: Level, now: datetime) -> Level:
        return "notify" if level == "wake" and not self.paging_armed(now) else level

    def snapshot(self) -> dict[str, str | None]:
        """Control state worth keeping across restarts."""
        return {k: (v.isoformat() if v else None)
                for k, v in (("paused_until", self.paused_until), ("disarmed_until", self.disarmed_until))}

    def restore(self, state: dict[str, str | None]) -> None:
        for k in ("paused_until", "disarmed_until"):
            v = state.get(k)
            setattr(self, k, datetime.fromisoformat(v) if v else None)

    def evaluate(self, msg: MessageView, now: datetime) -> list[CompiledRule]:
        if not self._seen.add((msg.chat_id, msg.msg_id)):
            return []
        if self.paused_until and now < self.paused_until:
            return []
        if self.max_age and (now - msg.date).total_seconds() > self.max_age:
            return []
        fired = []
        for rule in self.rules:
            if not rule.matches(msg) or not rule.active_at(now, self.tz):
                continue
            group = (msg.chat_id, msg.grouped_id) if msg.grouped_id else None
            if group and group in rule.fired_groups:
                continue
            cd = rule.cfg.cooldown
            if cd and rule.last_fired and (now - rule.last_fired).total_seconds() < cd:
                continue
            rule.last_fired = now
            if group:
                rule.fired_groups[group] = None
                if len(rule.fired_groups) > 1000:
                    rule.fired_groups.popitem(last=False)
            fired.append(rule)
        return fired
