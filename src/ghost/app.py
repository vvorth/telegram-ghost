"""The running userbot: Telegram client, event handlers, poller, heartbeat, control commands."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from telethon import TelegramClient, events, functions, utils
from telethon.errors import FloodWaitError, MessageIdInvalidError, MessageNotModifiedError
from telethon.tl.custom import Message
from telethon.tl.types import Channel, ForumTopic

from . import __version__
from .config import Config, Level, RuleConfig, TelegramCreds
from .catchup import MissedHit, build_summary, summary_notifiers
from .followup import Key, Tracker, alert_key
from .notifiers import Alert, Dispatcher, build_notifiers
from .rules import FOREVER, CompiledRule, Engine, MessageView, parse_duration

log = logging.getLogger(__name__)

HEALTH_FILE = Path(os.environ.get("GHOST_HEALTH_FILE", "/tmp/ghost.health"))


def state_file(creds: TelegramCreds) -> Path:
    """Pause/disarm state, kept next to the session so it survives restarts."""
    return Path(os.environ.get("GHOST_STATE_FILE") or Path(creds.session).parent / "ghost-state.json")


def make_client(creds: TelegramCreds) -> TelegramClient:
    return TelegramClient(
        creds.session,
        creds.api_id,
        creds.api_hash,
        device_model="telegram-ghost",
        system_version="Linux",
        app_version=__version__,
        connection_retries=None,  # retry forever; the whole point is to stay connected
        retry_delay=5,
        auto_reconnect=True,
        catch_up=True,  # fetch updates missed while disconnected
        flood_sleep_threshold=60,
    )


def message_link(chat: object, msg_id: int) -> str | None:
    if isinstance(chat, Channel):  # channels and supergroups
        if chat.username:
            return f"https://t.me/{chat.username}/{msg_id}"
        return f"https://t.me/c/{chat.id}/{msg_id}"
    return None


def topic_of(msg: Message) -> int:
    """Forum topic id of a message in a forum group. Topic ids are the id of the topic's
    first message; the General topic is 1 and its messages carry no topic marker."""
    r = msg.reply_to
    if r is not None and getattr(r, "forum_topic", False):
        return r.reply_to_top_id or r.reply_to_msg_id
    return 1


async def fetch_forum_topics(client: TelegramClient, chat: object) -> dict[int, str]:
    """All topics of a forum group: topic id -> title."""
    out: dict[int, str] = {1: "General"}
    offset_date, offset_id, offset_topic = None, 0, 0
    for _ in range(50):  # at most 5000 topics
        res = await client(functions.messages.GetForumTopicsRequest(
            peer=chat, offset_date=offset_date, offset_id=offset_id, offset_topic=offset_topic, limit=100))
        topics = [t for t in res.topics if isinstance(t, ForumTopic)]
        for t in topics:
            out[t.id] = t.title
        if len(res.topics) < 100 or not topics:
            break
        last = topics[-1]
        top = next((m for m in res.messages if m.id == last.top_message), None)
        offset_date, offset_id, offset_topic = (top.date if top else last.date), last.top_message, last.id
    return out


class Ghost:
    def __init__(self, cfg: Config, creds: TelegramCreds) -> None:
        self.cfg = cfg
        self.client = make_client(creds)
        self.tz = ZoneInfo(cfg.settings.timezone)
        self.http = httpx.AsyncClient(timeout=20, headers={"User-Agent": f"telegram-ghost/{__version__}"})
        self.dispatcher = Dispatcher(build_notifiers(cfg.notifiers, self.http))
        self.engine = Engine([], self.tz, cfg.settings.max_message_age)
        self.state_path = state_file(creds)
        self.status_msg_id: int | None = None  # the pinned live status in Saved Messages
        self.saved_cursors: dict[int, int] = {}  # last processed message per chat, from the previous run
        self.down_since: datetime | None = None  # last time the previous run was known alive
        self.tracker = Tracker()  # delayed alerts and pages that may still be cancelled
        self.rules_by_name: dict[str, CompiledRule] = {}
        self._load_state()
        self.watched: set[int] = set()
        self.cursors: dict[int, int] = {}
        self.forums: dict[int, dict[int, str]] = {}  # forum chat id -> {topic id: title}
        self.started = datetime.now(UTC)
        self.alerts_sent = 0
        self.last_alert: str | None = None
        self.last_alert_short: str | None = None  # for the pinned status
        self._stopping = False
        self._pin_lock = asyncio.Lock()
        self._pin_text: str | None = None

    # ---------------------------------------------------------------- startup

    async def run(self) -> int:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self._request_stop)

        await self.client.connect()
        if not await self.client.is_user_authorized():
            log.error("Telegram session is not authorized. Run `ghost login` first.")
            return 2
        self.me = await self.client.get_me()
        log.info("logged in as %s (id=%s)", utils.get_display_name(self.me), self.me.id)

        log.info("loading dialogs to warm the entity cache...")
        await self.client.get_dialogs()
        rules = [await self._compile(r) for r in self.cfg.rules]
        self.engine.rules = rules
        self.rules_by_name = {r.name: r for r in rules}
        self.tracker.forget_rules(set(self.rules_by_name))
        self.watched = set().union(*(r.chat_ids for r in rules))
        log.info("watching %d chat(s) with %d rule(s); notifiers: %s",
                 len(self.watched), len(rules), ", ".join(self.dispatcher.notifiers))
        await self._init_cursors()

        self.client.add_event_handler(self._on_new_message, events.NewMessage(func=lambda e: e.chat_id in self.watched))
        self.client.add_event_handler(self._on_edit, events.MessageEdited(func=lambda e: e.chat_id in self.watched))
        prefix = re.compile(rf"^{re.escape(self.cfg.settings.control_prefix)}(\s|$)", re.IGNORECASE)
        self.client.add_event_handler(self._on_control, events.NewMessage(chats=[self.me.id], outgoing=True, pattern=prefix))

        tasks = [asyncio.create_task(self._heartbeat_loop()), asyncio.create_task(self._followup_loop())]
        if self.cfg.settings.poll_interval:
            tasks.append(asyncio.create_task(self._poll_loop()))
        if self.cfg.settings.status_pin:
            tasks.append(asyncio.create_task(self._pin_loop()))
        try:
            await self.client.run_until_disconnected()
        finally:
            for t in tasks:
                t.cancel()
            await self.http.aclose()
        if self._stopping:
            log.info("stopped")
            return 0
        log.error("disconnected from Telegram unexpectedly")
        return 1

    def _load_state(self) -> None:
        try:
            state = json.loads(self.state_path.read_text())
            self.engine.restore(state)
            self.status_msg_id = state.get("status_msg_id")
            self.saved_cursors = {int(k): int(v) for k, v in (state.get("cursors") or {}).items()}
            self.down_since = datetime.fromisoformat(state["alive_at"]) if state.get("alive_at") else None
            self.tracker.restore(state)
        except FileNotFoundError:
            return
        except Exception as e:  # noqa: BLE001
            log.warning("ignoring unreadable state file %s: %s", self.state_path, e)
            return
        if not self.engine.paging_armed(datetime.now(UTC)):
            log.warning("paging is DISARMED (%s): wake alerts are sent as notify", self._until(self.engine.disarmed_until))

    def _save_state(self) -> None:
        try:
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                **self.engine.snapshot(),
                "status_msg_id": self.status_msg_id,
                "cursors": {str(k): v for k, v in {**self.saved_cursors, **self.cursors}.items()},
                "alive_at": datetime.now(UTC).isoformat(),
                **self.tracker.snapshot(),
            }))
            tmp.replace(self.state_path)
        except OSError as e:
            log.warning("cannot save state to %s (it will reset on restart): %s", self.state_path, e)

    def _until(self, t: datetime | None) -> str:
        if t is None:
            return "-"
        return "until re-armed" if t == FOREVER else f"until {t.astimezone(self.tz):%Y-%m-%d %H:%M}"

    def _request_stop(self) -> None:
        log.info("shutting down...")
        self._stopping = True
        asyncio.ensure_future(self._shutdown())

    async def _shutdown(self) -> None:
        if self.cfg.settings.status_pin:
            try:
                await asyncio.wait_for(self._refresh_pin(stopped=True), 5)
            except Exception as e:  # noqa: BLE001
                log.warning("cannot mark the pinned status as stopped: %s", type(e).__name__)
        self._save_state()
        await self.client.disconnect()

    async def _resolve(self, ref: int | str) -> int:
        try:
            return await self.client.get_peer_id(ref)
        except Exception as e:
            raise SystemExit(f"cannot resolve {ref!r}: {e}. Use `ghost list-chats` to find ids.") from e

    async def _load_forum(self, chat_id: int) -> None:
        if chat_id in self.forums:
            return
        entity = await self.client.get_entity(chat_id)
        if not (isinstance(entity, Channel) and entity.forum):
            return
        try:
            self.forums[chat_id] = await fetch_forum_topics(self.client, entity)
        except Exception as e:  # noqa: BLE001
            log.warning("cannot list topics of %s (topic names won't resolve): %s", chat_id, e)
            self.forums[chat_id] = {1: "General"}

    def _topic_keys(self, rule: RuleConfig, chats: frozenset[int], refs: list[int | str]) -> frozenset[tuple[int, int]]:
        keys: set[tuple[int, int]] = set()
        forum_chats = [c for c in chats if c in self.forums]
        if refs and not forum_chats:
            log.warning("rule %r filters by topic, but none of its chats is a forum group; ignoring topics", rule.name)
        for ref in refs:
            found = False
            for c in forum_chats:
                if isinstance(ref, int):
                    tid: int | None = ref
                elif ref.strip().casefold() == "general":
                    tid = 1
                else:
                    tid = next((i for i, t in self.forums[c].items() if t.casefold() == ref.strip().casefold()), None)
                if tid is not None:
                    keys.add((c, tid))
                    found = True
            if forum_chats and not found:
                raise SystemExit(f"rule {rule.name!r}: no topic {ref!r} in its chats. Use `ghost list-topics <chat>`.")
        return frozenset(keys)

    async def _compile(self, rule: RuleConfig) -> CompiledRule:
        m = rule.match
        chats = frozenset([await self._resolve(c) for c in rule.chats])
        for c in chats:
            await self._load_forum(c)
        return CompiledRule(
            rule,
            chats,
            user_ids=frozenset([await self._resolve(u) for u in m.from_users]),
            exclude_user_ids=frozenset([await self._resolve(u) for u in m.exclude_users]),
            topics=self._topic_keys(rule, chats, m.topics),
            exclude_topics=self._topic_keys(rule, chats, m.exclude_topics),
        )

    async def _init_cursors(self) -> None:
        """Start each chat where the previous run stopped and check what arrived meanwhile.
        Chats without a saved position (first run, newly added) start at their newest message."""
        limit = self.cfg.settings.catchup_limit
        hits: list[MissedHit] = []
        truncated: list[str] = []
        for chat_id in self.watched:
            since = self.saved_cursors.get(chat_id) if limit else None
            try:
                if since is None:
                    latest = await self.client.get_messages(chat_id, limit=1)
                    self.cursors[chat_id] = latest[0].id if latest else 0
                    continue
                msgs = await self.client.get_messages(chat_id, min_id=since, limit=limit + 1)  # newest first
                self.cursors[chat_id] = max(since, msgs[0].id) if msgs else since
                if len(msgs) > limit:
                    msgs = msgs[:limit]
                    truncated.append(utils.get_display_name(await msgs[0].get_chat()) or str(chat_id))
                for m in reversed(msgs):
                    hits += await self._process(m, catchup=True)
            except Exception as e:  # noqa: BLE001
                log.warning("cannot read history of %s (polling and catch-up disabled for it): %s", chat_id, e)
        self.saved_cursors = {}  # forget chats that are no longer watched
        self._save_state()
        if hits:
            await self._send_missed(hits, truncated)
        elif self.down_since:
            log.info("caught up since %s: nothing missed", self.down_since.astimezone(self.tz))

    async def _send_missed(self, hits: list[MissedHit], truncated: list[str]) -> None:
        now = datetime.now(UTC)
        alert = build_summary(hits, self.down_since, now, self.tz, truncated)
        log.warning("%d alert(s) would have fired while down; sending a summary (%s)", len(hits), alert.level)
        results = await self.dispatcher.send(alert, summary_notifiers(hits))
        self._record_alert(alert, results)

    # ---------------------------------------------------------------- messages

    async def _on_new_message(self, event: events.NewMessage.Event) -> None:
        await self._process(event.message)

    async def _process(self, msg: Message, catchup: bool = False) -> list[MissedHit]:
        """Evaluate a message and send its alerts. With catchup, judge it as of when it
        arrived (pause, disarm, active hours, cooldown) and return the alerts instead."""
        chat_id = msg.chat_id
        if msg.id > self.cursors.get(chat_id, 0):
            self.cursors[chat_id] = msg.id
        when = msg.date if catchup else datetime.now(UTC)
        fired = self.engine.evaluate(self._view(msg), when)
        if not fired:
            return []
        now = datetime.now(UTC)
        delayed = [r for r in fired if r.cfg.delay and when + timedelta(seconds=r.cfg.delay) > now]
        for rule in delayed:  # alert later, and only if nobody has taken it by then
            due = when + timedelta(seconds=rule.cfg.delay)
            self.tracker.hold((chat_id, msg.id, rule.name), when, due)
            log.info("rule %r fired for message %s in %s; holding until %s", rule.name, msg.id, chat_id,
                     due.astimezone(self.tz).strftime("%H:%M:%S"))
        if delayed:
            self._save_state()
        fired = [r for r in fired if r not in delayed]
        if not fired:
            return []
        chat = await msg.get_chat()
        sender = await msg.get_sender()
        alerts = [(r, self._make_alert(r, msg, chat, sender, self.engine.effective_level(r.cfg.level, when))) for r in fired]
        if catchup:
            for rule, _ in alerts:
                log.info("rule %r would have fired for message %s in %s at %s", rule.name, msg.id, chat_id, msg.date)
            return [MissedHit(msg.date, alert, rule.cfg.notifiers) for rule, alert in alerts]
        for rule, alert in alerts:
            log.info("rule %r fired for message %s in %s", rule.name, msg.id, chat_id)
            await self._deliver(rule, msg, alert)
        self._save_state()  # so a restart never alerts on this message again
        return []

    def _view(self, msg: Message) -> MessageView:
        return MessageView(
            chat_id=msg.chat_id,
            msg_id=msg.id,
            text=msg.raw_text or "",
            sender_id=msg.sender_id,
            date=msg.date,
            outgoing=bool(msg.out),
            mentioned=bool(msg.mentioned),
            grouped_id=msg.grouped_id,
            topic_id=topic_of(msg) if msg.chat_id in self.forums else None,
        )

    async def _deliver(self, rule: CompiledRule, msg: Message, alert: Alert) -> None:
        self._record_alert(alert, await self.dispatcher.send(alert, rule.cfg.notifiers))
        if alert.level == "wake" and alert.key:  # keep watching while the page may still repeat
            self.tracker.page((msg.chat_id, msg.id, rule.name), datetime.now(UTC) + timedelta(seconds=self._page_span()))

    def _page_span(self) -> int:
        """How long a page can keep repeating after it is sent."""
        n = self.cfg.notifiers
        span = n.pushover.expire if n.pushover and n.pushover.wake_priority == 2 else 0
        if n.twilio:
            span = max(span, n.twilio.calls * n.twilio.gap_seconds)
        return span + 60

    # ---------------------------------------------------------------- follow-up: delayed alerts and live pages

    async def _on_edit(self, event: events.MessageEdited.Event) -> None:
        """Fast path: an edit that makes the message stop matching cancels its held alert
        or live page right away. (Edits can be lost; the follow-up loop re-reads anyway.)"""
        msg = event.message
        held, paged = self.tracker.of_message(msg.chat_id, msg.id)
        if held or paged:
            await self._recheck(held, paged, {(msg.chat_id, msg.id): msg})

    async def _followup_loop(self) -> None:
        last_page_check = 0.0
        while True:
            await asyncio.sleep(5)
            try:
                now = datetime.now(UTC)
                due = self.tracker.due(now)
                if due:
                    await self._fire_held(due)
                if self.tracker.paged and time.monotonic() - last_page_check >= 30:
                    last_page_check = time.monotonic()
                    self.tracker.expire_pages(now)
                    paged = list(self.tracker.paged)
                    await self._recheck([], paged, await self._fetch(paged))
            except FloodWaitError as e:
                log.warning("flood wait %ss in follow-up", e.seconds)
                await asyncio.sleep(e.seconds)
            except Exception:  # noqa: BLE001
                log.exception("follow-up failed")

    async def _fetch(self, keys: list[Key]) -> dict[tuple[int, int], Message | None]:
        """Current version of the messages behind keys (None = deleted), one request per chat."""
        by_chat: dict[int, set[int]] = {}
        for c, m, _ in keys:
            by_chat.setdefault(c, set()).add(m)
        out: dict[tuple[int, int], Message | None] = {}
        for c, ids in by_chat.items():
            ordered = sorted(ids)
            for mid, m in zip(ordered, await self.client.get_messages(c, ids=ordered)):
                out[(c, mid)] = m
        return out

    def _still_matches(self, key: Key, msg: Message | None) -> bool:
        rule = self.rules_by_name.get(key[2])
        return rule is not None and msg is not None and rule.matches(self._view(msg))

    def _drop_held(self, key: Key, why: str) -> None:
        fired_at = self.tracker.release(key)
        rule = self.rules_by_name.get(key[2])
        if rule and fired_at and rule.last_fired == fired_at:
            rule.last_fired = None  # an alert that never went out doesn't start a cooldown
        log.info("held alert of rule %r for message %s in %s dropped: %s", key[2], key[1], key[0], why)

    async def _recheck(self, held: list[Key], paged: list[Key], msgs: dict[tuple[int, int], Message | None]) -> None:
        changed = False
        for key in held:
            if key in self.tracker.held and not self._still_matches(key, msgs.get(key[:2])):
                self._drop_held(key, "the message changed or was deleted")
                changed = True
        for cm in {k[:2] for k in paged}:
            keys = [k for k in self.tracker.paged if k[:2] == cm]
            if not keys or any(self._still_matches(k, msgs.get(cm)) for k in keys):
                continue
            for k in keys:
                del self.tracker.paged[k]
            stopped = await self.dispatcher.cancel(alert_key(*cm))
            log.info("message %s in %s changed; page cancelled%s", cm[1], cm[0],
                     f" ({', '.join(stopped)})" if stopped else " (nothing was still repeating)")
            changed = True
        if changed:
            self._save_state()
            if self.cfg.settings.status_pin:
                asyncio.ensure_future(self._refresh_pin())

    async def _fire_held(self, keys: list[Key]) -> None:
        msgs = await self._fetch(keys)
        for key in keys:
            if key not in self.tracker.held:
                continue
            msg = msgs.get(key[:2])
            if not self._still_matches(key, msg):
                self._drop_held(key, "the message changed or was deleted")
                continue
            assert msg is not None
            self.tracker.release(key)
            now = datetime.now(UTC)
            if self.engine.paused_until and now < self.engine.paused_until:
                log.info("held alert of rule %r for message %s dropped: paused", key[2], key[1])
                continue
            rule = self.rules_by_name[key[2]]
            alert = self._make_alert(rule, msg, await msg.get_chat(), await msg.get_sender(),
                                     self.engine.effective_level(rule.cfg.level, now))
            log.info("rule %r: message %s in %s unchanged after %ss; alerting", rule.name, key[1], key[0], rule.cfg.delay)
            await self._deliver(rule, msg, alert)
        self._save_state()

    def _record_alert(self, alert: Alert, results: dict[str, str | None]) -> None:
        self.alerts_sent += 1
        self.last_alert = f"{datetime.now(self.tz):%Y-%m-%d %H:%M} {alert.title} ({_fmt_results(results)})"
        failed = [n for n, err in results.items() if err is not None]
        self.last_alert_short = (f"{datetime.now(self.tz):%H:%M} {alert.title}"
                                 + (f" ⚠️ failed: {', '.join(failed)}" if failed else ""))
        if self.cfg.settings.status_pin:
            asyncio.ensure_future(self._refresh_pin())

    def _make_alert(self, rule: CompiledRule, msg: Message, chat: object, sender: object, level: Level) -> Alert:
        chat_name = utils.get_display_name(chat) if chat else str(msg.chat_id)
        where = chat_name
        topics = self.forums.get(msg.chat_id)
        if topics is not None:
            tid = topic_of(msg)
            where += f" › {topics.get(tid, f'topic {tid}')}"
        sender_name = utils.get_display_name(sender) if sender else ""
        text = msg.raw_text or ("[media]" if msg.media else "[no text]")
        body = f"{sender_name}: {text}" if sender_name and sender_name != chat_name else text
        if level != rule.cfg.level:
            body = f"[paging disarmed: would have paged]\n{body}"
        return Alert(title=f"{rule.name} · {where}", body=body, level=level, url=message_link(chat, msg.id),
                     key=alert_key(msg.chat_id, msg.id))

    # ---------------------------------------------------------------- background loops

    async def _poll_loop(self) -> None:
        """Safety net: Telegram occasionally drops or delays updates (notably for big
        channels). Periodically fetch anything newer than what we have seen."""
        while True:
            await asyncio.sleep(self.cfg.settings.poll_interval)
            for chat_id, last in list(self.cursors.items()):
                try:
                    msgs = await self.client.get_messages(chat_id, min_id=last, limit=50)
                    for m in reversed(msgs):
                        await self._process(m)
                except FloodWaitError as e:
                    log.warning("flood wait %ss while polling", e.seconds)
                    await asyncio.sleep(e.seconds)
                except Exception:  # noqa: BLE001
                    log.exception("polling %s failed", chat_id)

    async def _heartbeat_loop(self) -> None:
        """Touches HEALTH_FILE (container healthcheck) and pings heartbeat_url (dead man's
        switch) only after a real API round-trip succeeds."""
        s = self.cfg.settings
        last_ping = 0.0
        while True:
            try:
                await self.client(functions.updates.GetStateRequest())
                HEALTH_FILE.touch()
                self._save_state()  # read positions + "alive at", for catching up after downtime
                if s.heartbeat_url and time.monotonic() - last_ping >= s.heartbeat_interval:
                    await self.http.get(s.heartbeat_url)
                    last_ping = time.monotonic()
            except Exception as e:  # noqa: BLE001
                log.warning("heartbeat failed: %s", type(e).__name__)
            await asyncio.sleep(30)

    # ---------------------------------------------------------------- pinned live status

    def render_pin(self, now: datetime, stopped: bool = False) -> str:
        e = self.engine
        if stopped:
            head = "⚫ STOPPED: no alerts until it restarts"
        elif e.paused_until and e.paused_until > now:
            head = f"⏸ PAUSED {self._until(e.paused_until)}: no alerts at all"
        elif not e.paging_armed(now):
            head = f"🟡 paging DISARMED {self._until(e.disarmed_until)}: wake alerts sent as notify"
        else:
            head = "🟢 armed: paging on"
        p = self.cfg.settings.control_prefix
        return "\n".join([
            f"👻 telegram-ghost · {head}",
            f"watching {len(self.watched)} chats · {len(e.rules)} rules · {', '.join(self.dispatcher.notifiers)}",
            f"alerts: {self.alerts_sent} · last: {self.last_alert_short or '-'}"
            + (f" · holding {len(self.tracker.held)}" if self.tracker.held else "")
            + (f" · paging {len({k[:2] for k in self.tracker.paged})}" if self.tracker.paged else ""),
            f"updated {now.astimezone(self.tz):%Y-%m-%d %H:%M %Z}"
            + ("" if stopped else f" (refreshes every {self.cfg.settings.status_interval // 60 or 1} min; older = bot is down)"),
            f"{p} arm · {p} disarm 8h · {p} pause 1h · {p} resume · {p} help",
        ])

    async def _refresh_pin(self, stopped: bool = False) -> None:
        """Edit the pinned status in Saved Messages; create and pin it if it is missing."""
        async with self._pin_lock:
            text = self.render_pin(datetime.now(UTC), stopped)
            if text == self._pin_text:
                return
            if self.status_msg_id is not None:
                try:
                    await self.client.edit_message("me", self.status_msg_id, text, parse_mode=None)
                    self._pin_text = text
                    return
                except MessageNotModifiedError:
                    self._pin_text = text
                    return
                except MessageIdInvalidError:
                    log.info("pinned status message is gone; posting a new one")
            msg = await self.client.send_message("me", text, silent=True, parse_mode=None)
            await self.client.pin_message("me", msg, notify=False)
            self.status_msg_id = msg.id
            self._pin_text = text
            self._save_state()

    async def _pin_loop(self) -> None:
        while True:
            try:
                await self._refresh_pin()
            except FloodWaitError as e:
                log.warning("flood wait %ss while updating the pinned status", e.seconds)
                await asyncio.sleep(e.seconds)
            except Exception:  # noqa: BLE001
                log.exception("updating the pinned status failed")
            await asyncio.sleep(self.cfg.settings.status_interval)

    # ---------------------------------------------------------------- control commands

    async def _on_control(self, event: events.NewMessage.Event) -> None:
        args = event.raw_text.split()[1:]
        cmd, rest = (args[0].lower(), args[1:]) if args else ("status", [])
        try:
            reply = await self._control(cmd, rest)
        except ValueError as e:
            reply = f"error: {e}"
        await event.reply(reply)
        if self.cfg.settings.status_pin and cmd in ("arm", "disarm", "pause", "resume", "pin"):
            await self._refresh_pin()

    async def _control(self, cmd: str, args: list[str]) -> str:
        p = self.cfg.settings.control_prefix
        now = datetime.now(UTC)
        if cmd == "status":
            paused = self.engine.paused_until
            return "\n".join([
                f"telegram-ghost {__version__}",
                f"up since {self.started.astimezone(self.tz):%Y-%m-%d %H:%M %Z}",
                f"connected: {self.client.is_connected()}",
                f"watching {len(self.watched)} chats, {len(self.engine.rules)} rules",
                f"notifiers: {', '.join(self.dispatcher.notifiers)}",
                f"paused {self._until(paused)}" if paused and paused > now else "active",
                "paging: armed" if self.engine.paging_armed(now)
                else f"paging: DISARMED {self._until(self.engine.disarmed_until)} (wake alerts sent as notify)",
                f"alerts sent: {self.alerts_sent}",
                f"held (delayed) alerts: {len(self.tracker.held)}, live pages watched: {len(self.tracker.paged)}",
                f"last alert: {self.last_alert or '-'}",
            ])
        if cmd == "pause":
            self.engine.paused_until = now + parse_duration(args[0] if args else "1h")
            self._save_state()
            return f"paused {self._until(self.engine.paused_until)}"
        if cmd == "resume":
            self.engine.paused_until = None
            self._save_state()
            return "resumed"
        if cmd == "disarm":
            self.engine.disarmed_until = now + parse_duration(args[0]) if args else FOREVER
            self._save_state()
            log.info("paging disarmed %s", self._until(self.engine.disarmed_until))
            return (f"paging DISARMED {self._until(self.engine.disarmed_until)}: "
                    f"wake rules alert as notify (no DND override). `{p} arm` to re-arm")
        if cmd == "arm":
            self.engine.disarmed_until = None
            self._save_state()
            log.info("paging armed")
            return "paging armed: wake rules page again"
        if cmd == "test":
            level = args[0] if args else "notify"
            if level not in ("wake", "notify"):
                raise ValueError("level must be wake or notify")
            results = await self.dispatcher.send(Alert("telegram-ghost test", f"Test alert ({level})", level))  # type: ignore[arg-type]
            note = "" if self.engine.paging_armed(now) else "\n(note: paging is disarmed, real wake alerts go out as notify)"
            return f"test {level}: {_fmt_results(results)}{note}"
        if cmd == "pin":
            if not self.cfg.settings.status_pin:
                return "the pinned status is off (settings.status_pin)"
            async with self._pin_lock:
                old, self.status_msg_id, self._pin_text = self.status_msg_id, None, None
                if old is not None:
                    await self.client.delete_messages("me", [old])
            return "status re-posted and pinned"
        if cmd == "rules":
            return "\n".join(
                f"• {r.name}: {r.cfg.level}, {len(r.chat_ids)} chat(s)"
                + (f", {len(r.topics)} topic(s)" if r.topics else "")
                + (f", {r.cfg.active_hours}" if r.cfg.active_hours else "")
                + (f", cooldown {r.cfg.cooldown}s" if r.cfg.cooldown else "")
                for r in self.engine.rules
            ) or "no rules"
        return "\n".join([
            f"{p} status",
            f"{p} rules",
            f"{p} arm | {p} disarm [8h]   (paging on/off; no duration = until armed)",
            f"{p} pause [30m|2h|1d] | {p} resume   (all alerts)",
            f"{p} test [notify|wake]",
            f"{p} pin   (re-post the pinned live status)",
        ])


def _fmt_results(results: dict[str, str | None]) -> str:
    return ", ".join(f"{n}: {'ok' if err is None else 'FAILED ' + err}" for n, err in results.items())
