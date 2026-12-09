"""The running userbot: Telegram client, event handlers, poller, heartbeat, control commands."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
import time
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from telethon import TelegramClient, events, functions, utils
from telethon.errors import FloodWaitError
from telethon.tl.custom import Message
from telethon.tl.types import Channel

from . import __version__
from .config import Config, RuleConfig, TelegramCreds
from .notifiers import Alert, Dispatcher, build_notifiers
from .rules import CompiledRule, Engine, MessageView, parse_duration

log = logging.getLogger(__name__)

HEALTH_FILE = Path(os.environ.get("GHOST_HEALTH_FILE", "/tmp/ghost.health"))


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


class Ghost:
    def __init__(self, cfg: Config, creds: TelegramCreds) -> None:
        self.cfg = cfg
        self.client = make_client(creds)
        self.tz = ZoneInfo(cfg.settings.timezone)
        self.http = httpx.AsyncClient(timeout=20, headers={"User-Agent": f"telegram-ghost/{__version__}"})
        self.dispatcher = Dispatcher(build_notifiers(cfg.notifiers, self.http))
        self.engine = Engine([], self.tz, cfg.settings.max_message_age)
        self.watched: set[int] = set()
        self.cursors: dict[int, int] = {}
        self.started = datetime.now(UTC)
        self.alerts_sent = 0
        self.last_alert: str | None = None
        self._stopping = False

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
        self.watched = set().union(*(r.chat_ids for r in rules))
        log.info("watching %d chat(s) with %d rule(s); notifiers: %s",
                 len(self.watched), len(rules), ", ".join(self.dispatcher.notifiers))
        await self._init_cursors()

        self.client.add_event_handler(self._on_new_message, events.NewMessage(func=lambda e: e.chat_id in self.watched))
        prefix = re.compile(rf"^{re.escape(self.cfg.settings.control_prefix)}(\s|$)", re.IGNORECASE)
        self.client.add_event_handler(self._on_control, events.NewMessage(chats=[self.me.id], outgoing=True, pattern=prefix))

        tasks = [asyncio.create_task(self._heartbeat_loop())]
        if self.cfg.settings.poll_interval:
            tasks.append(asyncio.create_task(self._poll_loop()))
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

    def _request_stop(self) -> None:
        log.info("shutting down...")
        self._stopping = True
        asyncio.ensure_future(self.client.disconnect())

    async def _resolve(self, ref: int | str) -> int:
        try:
            return await self.client.get_peer_id(ref)
        except Exception as e:
            raise SystemExit(f"cannot resolve {ref!r}: {e}. Use `ghost list-chats` to find ids.") from e

    async def _compile(self, rule: RuleConfig) -> CompiledRule:
        chats = frozenset([await self._resolve(c) for c in rule.chats])
        users = frozenset([await self._resolve(u) for u in rule.match.from_users])
        return CompiledRule(rule, chats, users)

    async def _init_cursors(self) -> None:
        for chat_id in self.watched:
            try:
                latest = await self.client.get_messages(chat_id, limit=1)
                self.cursors[chat_id] = latest[0].id if latest else 0
            except Exception as e:  # noqa: BLE001
                log.warning("cannot read history of %s (polling disabled for it): %s", chat_id, e)

    # ---------------------------------------------------------------- messages

    async def _on_new_message(self, event: events.NewMessage.Event) -> None:
        await self._process(event.message)

    async def _process(self, msg: Message) -> None:
        chat_id = msg.chat_id
        if msg.id > self.cursors.get(chat_id, 0):
            self.cursors[chat_id] = msg.id
        view = MessageView(
            chat_id=chat_id,
            msg_id=msg.id,
            text=msg.raw_text or "",
            sender_id=msg.sender_id,
            date=msg.date,
            outgoing=bool(msg.out),
            mentioned=bool(msg.mentioned),
            grouped_id=msg.grouped_id,
        )
        fired = self.engine.evaluate(view, datetime.now(UTC))
        if not fired:
            return
        chat = await msg.get_chat()
        sender = await msg.get_sender()
        for rule in fired:
            alert = self._make_alert(rule, msg, chat, sender)
            log.info("rule %r fired for message %s in %s", rule.name, msg.id, chat_id)
            results = await self.dispatcher.send(alert, rule.cfg.notifiers)
            self.alerts_sent += 1
            self.last_alert = f"{datetime.now(self.tz):%Y-%m-%d %H:%M} {alert.title} ({_fmt_results(results)})"

    def _make_alert(self, rule: CompiledRule, msg: Message, chat: object, sender: object) -> Alert:
        chat_name = utils.get_display_name(chat) if chat else str(msg.chat_id)
        sender_name = utils.get_display_name(sender) if sender else ""
        text = msg.raw_text or ("[media]" if msg.media else "[no text]")
        body = f"{sender_name}: {text}" if sender_name and sender_name != chat_name else text
        return Alert(title=f"{rule.name} · {chat_name}", body=body, level=rule.cfg.level, url=message_link(chat, msg.id))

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
                if s.heartbeat_url and time.monotonic() - last_ping >= s.heartbeat_interval:
                    await self.http.get(s.heartbeat_url)
                    last_ping = time.monotonic()
            except Exception as e:  # noqa: BLE001
                log.warning("heartbeat failed: %s", type(e).__name__)
            await asyncio.sleep(30)

    # ---------------------------------------------------------------- control commands

    async def _on_control(self, event: events.NewMessage.Event) -> None:
        args = event.raw_text.split()[1:]
        cmd, rest = (args[0].lower(), args[1:]) if args else ("status", [])
        try:
            reply = await self._control(cmd, rest)
        except ValueError as e:
            reply = f"error: {e}"
        await event.reply(reply)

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
                f"paused until {paused.astimezone(self.tz):%Y-%m-%d %H:%M}" if paused and paused > now else "active",
                f"alerts sent: {self.alerts_sent}",
                f"last alert: {self.last_alert or '-'}",
            ])
        if cmd == "pause":
            self.engine.paused_until = now + parse_duration(args[0] if args else "1h")
            return f"paused until {self.engine.paused_until.astimezone(self.tz):%Y-%m-%d %H:%M}"
        if cmd == "resume":
            self.engine.paused_until = None
            return "resumed"
        if cmd == "test":
            level = args[0] if args else "notify"
            if level not in ("wake", "notify"):
                raise ValueError("level must be wake or notify")
            results = await self.dispatcher.send(Alert("telegram-ghost test", f"Test alert ({level})", level))  # type: ignore[arg-type]
            return f"test {level}: {_fmt_results(results)}"
        if cmd == "rules":
            return "\n".join(
                f"• {r.name}: {r.cfg.level}, {len(r.chat_ids)} chat(s)"
                + (f", {r.cfg.active_hours}" if r.cfg.active_hours else "")
                + (f", cooldown {r.cfg.cooldown}s" if r.cfg.cooldown else "")
                for r in self.engine.rules
            ) or "no rules"
        return (f"{p} status | {p} rules | {p} pause [30m|2h|1d] | {p} resume | {p} test [notify|wake]")


def _fmt_results(results: dict[str, str | None]) -> str:
    return ", ".join(f"{n}: {'ok' if err is None else 'FAILED ' + err}" for n, err in results.items())
