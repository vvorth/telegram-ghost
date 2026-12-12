"""Follow-up on alerts whose message may still change.

- held: an alert of a rule with `delay` waits; when it is due, the message is read again
  and alerts only if it still matches the rule (nobody took it in the meantime).
- paged: a wake alert that went out keeps being watched while the page may still repeat;
  if the message stops matching (set in progress, resolved...), the page is cancelled.

Pure bookkeeping, no Telegram I/O, so it can be unit-tested and saved across restarts."""

from __future__ import annotations

from datetime import datetime

Key = tuple[int, int, str]  # (chat_id, msg_id, rule name)


def alert_key(chat_id: int, msg_id: int) -> str:
    """Tag that identifies the alerts of one message at the notifiers (e.g. Pushover tags)."""
    return f"ghost_{chat_id}_{msg_id}"


class Tracker:
    def __init__(self) -> None:
        self.held: dict[Key, datetime] = {}  # -> when to re-check and alert
        self.held_since: dict[Key, datetime] = {}  # -> when the rule fired (to undo its cooldown)
        self.paged: dict[Key, datetime] = {}  # -> watch until (the page cannot repeat after that)

    def hold(self, key: Key, fired_at: datetime, due: datetime) -> None:
        self.held[key] = due
        self.held_since[key] = fired_at

    def release(self, key: Key) -> datetime | None:
        """Forget a held alert; returns when its rule fired."""
        self.held.pop(key, None)
        return self.held_since.pop(key, None)

    def due(self, now: datetime) -> list[Key]:
        return sorted((k for k, t in self.held.items() if t <= now), key=lambda k: self.held[k])

    def page(self, key: Key, until: datetime) -> None:
        self.paged[key] = until

    def expire_pages(self, now: datetime) -> None:
        for k in [k for k, t in self.paged.items() if t <= now]:
            del self.paged[k]

    def of_message(self, chat_id: int, msg_id: int) -> tuple[list[Key], list[Key]]:
        """(held keys, paged keys) of one message."""
        return ([k for k in self.held if k[:2] == (chat_id, msg_id)],
                [k for k in self.paged if k[:2] == (chat_id, msg_id)])

    def forget_rules(self, keep: set[str]) -> None:
        """Drop entries of rules that no longer exist (config changed between runs)."""
        for k in [k for k in self.held if k[2] not in keep]:
            self.release(k)
        for k in [k for k in self.paged if k[2] not in keep]:
            del self.paged[k]

    def snapshot(self) -> dict[str, list[list[object]]]:
        return {
            "held": [[c, m, r, t.isoformat(), self.held_since[(c, m, r)].isoformat()] for (c, m, r), t in self.held.items()],
            "paged": [[c, m, r, t.isoformat()] for (c, m, r), t in self.paged.items()],
        }

    def restore(self, state: dict[str, list[list[object]]]) -> None:
        for c, m, r, due, since in state.get("held") or []:
            self.hold((int(c), int(m), str(r)), datetime.fromisoformat(str(since)), datetime.fromisoformat(str(due)))
        for c, m, r, until in state.get("paged") or []:
            self.page((int(c), int(m), str(r)), datetime.fromisoformat(str(until)))
