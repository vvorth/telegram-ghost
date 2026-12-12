"""Alert delivery backends. Each one turns an Alert into an HTTP call."""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from xml.sax.saxutils import escape as xml_escape

import httpx

from .config import Level, NotifiersConfig, NtfyConfig, PushoverConfig, TelegramBotConfig, TwilioConfig

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Alert:
    title: str
    body: str
    level: Level
    url: str | None = None
    key: str | None = None  # identifies the source message, so a page can be cancelled later


class Notifier(ABC):
    name: str

    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http

    @abstractmethod
    async def send(self, alert: Alert) -> None: ...

    async def cancel(self, key: str) -> bool:
        """Stop a page still in progress (repeats, follow-up calls). True if anything was cancelled."""
        return False


class NtfyNotifier(Notifier):
    name = "ntfy"

    def __init__(self, cfg: NtfyConfig, http: httpx.AsyncClient) -> None:
        super().__init__(http)
        self.cfg = cfg

    async def send(self, alert: Alert) -> None:
        wake = alert.level == "wake"
        payload: dict[str, object] = {
            "topic": self.cfg.topic,
            "title": alert.title[:200],
            "message": alert.body[:3500] or "(empty)",
            "priority": self.cfg.wake_priority if wake else self.cfg.notify_priority,
            "tags": ["rotating_light"] if wake else ["speech_balloon"],
        }
        if alert.url:
            payload["click"] = alert.url
        headers = {"Authorization": f"Bearer {self.cfg.token}"} if self.cfg.token else {}
        r = await self.http.post(self.cfg.server.rstrip("/") + "/", json=payload, headers=headers)
        r.raise_for_status()


class PushoverNotifier(Notifier):
    name = "pushover"
    API = "https://api.pushover.net/1/messages.json"

    def __init__(self, cfg: PushoverConfig, http: httpx.AsyncClient) -> None:
        super().__init__(http)
        self.cfg = cfg

    async def send(self, alert: Alert) -> None:
        priority = self.cfg.wake_priority if alert.level == "wake" else self.cfg.notify_priority
        data: dict[str, str | int] = {
            "token": self.cfg.app_token,
            "user": self.cfg.user_key,
            "title": alert.title[:250],
            "message": alert.body[:1024] or "(empty)",
            "priority": priority,
        }
        if priority == 2:  # emergency: repeats until acknowledged in the app
            data["retry"] = self.cfg.retry
            data["expire"] = self.cfg.expire
            if alert.key:
                data["tags"] = alert.key  # lets cancel() stop the repeats
        if alert.url:
            data["url"] = alert.url[:512]
        sound = (self.cfg.wake_sound if alert.level == "wake" else None) or self.cfg.sound
        if sound:
            data["sound"] = sound
        if self.cfg.device:
            data["device"] = self.cfg.device
        r = await self.http.post(self.API, data=data)
        r.raise_for_status()

    async def cancel(self, key: str) -> bool:
        r = await self.http.post(f"https://api.pushover.net/1/receipts/cancel_by_tag/{key}.json",
                                 data={"token": self.cfg.app_token})
        r.raise_for_status()
        body = r.json()
        return bool(body.get("canceled", body.get("status") == 1))  # "canceled" = how many pages were stopped


class TelegramBotNotifier(Notifier):
    """Sends via a regular Bot API bot, so the alert arrives as a normal incoming Telegram
    notification (messages you send to yourself never notify)."""

    name = "telegram_bot"

    def __init__(self, cfg: TelegramBotConfig, http: httpx.AsyncClient) -> None:
        super().__init__(http)
        self.cfg = cfg

    async def send(self, alert: Alert) -> None:
        text = f"{'⏰ ' if alert.level == 'wake' else ''}{alert.title}\n\n{alert.body}"
        if alert.url:
            text += f"\n\n{alert.url}"
        r = await self.http.post(
            f"https://api.telegram.org/bot{self.cfg.token}/sendMessage",
            json={"chat_id": self.cfg.chat_id, "text": text[:4000], "link_preview_options": {"is_disabled": True}},
        )
        r.raise_for_status()


class TwilioNotifier(Notifier):
    """Places real phone calls. The dialer is the most privileged thing on a phone: with
    Android's "repeat callers" or "starred contacts" DND exception, it rings through."""

    name = "twilio"

    def __init__(self, cfg: TwilioConfig, http: httpx.AsyncClient) -> None:
        super().__init__(http)
        self.cfg = cfg
        self._repeats: dict[str, asyncio.Task[None]] = {}
        self._background: set[asyncio.Task[None]] = set()

    async def _call(self, twiml: str) -> None:
        r = await self.http.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{self.cfg.account_sid}/Calls.json",
            data={"To": self.cfg.to_number, "From": self.cfg.from_number, "Twiml": twiml},
            auth=(self.cfg.account_sid, self.cfg.auth_token),
        )
        r.raise_for_status()

    async def _repeat(self, twiml: str) -> None:
        for _ in range(self.cfg.calls - 1):
            await asyncio.sleep(self.cfg.gap_seconds)
            try:
                await self._call(twiml)
            except Exception as e:  # noqa: BLE001
                log.warning("twilio repeat call failed: %s", describe_error(e))

    async def send(self, alert: Alert) -> None:
        if alert.level != "wake" and not self.cfg.on_notify:
            return
        say = xml_escape(f"Telegram alert. {alert.title}. {alert.body[:200]}")
        twiml = f'<Response><Say loop="3">{say}</Say></Response>'
        await self._call(twiml)  # first call awaited so failures are reported/retried
        if self.cfg.calls > 1:
            task = asyncio.create_task(self._repeat(twiml))
            self._background.add(task)
            task.add_done_callback(self._background.discard)
            if alert.key:
                self._repeats[alert.key] = task
                task.add_done_callback(lambda _t, k=alert.key: self._repeats.pop(k, None))

    async def cancel(self, key: str) -> bool:
        task = self._repeats.pop(key, None)
        if task is None or task.done():
            return False
        task.cancel()
        return True


def build_notifiers(cfg: NotifiersConfig, http: httpx.AsyncClient) -> dict[str, Notifier]:
    out: dict[str, Notifier] = {}
    if cfg.ntfy:
        out["ntfy"] = NtfyNotifier(cfg.ntfy, http)
    if cfg.pushover:
        out["pushover"] = PushoverNotifier(cfg.pushover, http)
    if cfg.telegram_bot:
        out["telegram_bot"] = TelegramBotNotifier(cfg.telegram_bot, http)
    if cfg.twilio:
        out["twilio"] = TwilioNotifier(cfg.twilio, http)
    return out


def describe_error(e: BaseException) -> str:
    """Error text without request URLs (the Telegram Bot API puts the token in the URL)."""
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code}: {e.response.text[:200]}"
    if isinstance(e, httpx.HTTPError):
        return type(e).__name__
    return f"{type(e).__name__}: {e}"


class Dispatcher:
    def __init__(self, notifiers: dict[str, Notifier], attempts: int = 3, backoff: float = 2.0) -> None:
        self.notifiers = notifiers
        self.attempts = attempts
        self.backoff = backoff

    async def send(self, alert: Alert, only: list[str] | None = None) -> dict[str, str | None]:
        """Send to all (or the named) notifiers concurrently. Returns name -> error or None."""
        names = only or list(self.notifiers)
        results = await asyncio.gather(*(self._send_one(self.notifiers[n], alert) for n in names))
        return dict(zip(names, results))

    async def cancel(self, key: str) -> list[str]:
        """Cancel the pages of one message everywhere; returns the notifiers that stopped something."""
        async def one(n: Notifier) -> bool:
            try:
                return await n.cancel(key)
            except Exception as e:  # noqa: BLE001
                log.warning("notifier %s could not cancel %s: %s", n.name, key, describe_error(e))
                return False
        done = await asyncio.gather(*(one(n) for n in self.notifiers.values()))
        return [name for name, ok in zip(self.notifiers, done) if ok]

    async def _send_one(self, notifier: Notifier, alert: Alert) -> str | None:
        err = None
        for attempt in range(1, self.attempts + 1):
            try:
                await notifier.send(alert)
                return None
            except Exception as e:  # noqa: BLE001
                err = describe_error(e)
                log.warning("notifier %s failed (attempt %d/%d): %s", notifier.name, attempt, self.attempts, err)
                if attempt < self.attempts:
                    await asyncio.sleep(self.backoff**attempt)
        log.error("notifier %s gave up: %s", notifier.name, err)
        return err
