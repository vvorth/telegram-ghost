"""Configuration: a YAML file with ${ENV} interpolation, plus Telegram credentials from the environment."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from typing import Literal, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

Level = Literal["wake", "notify"]
ChatRef = int | str

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")


class ConfigError(Exception):
    pass


def interpolate_env(text: str, env: Mapping[str, str] | None = None) -> str:
    """Replace ${VAR} and ${VAR:-default}. Comment lines are left alone so commented-out
    sections may reference variables that are not set."""
    env = os.environ if env is None else env

    def repl(m: re.Match[str]) -> str:
        name, default = m.group(1), m.group(2)
        value = env.get(name)
        if value:
            return value
        if default is not None:
            return default
        raise ConfigError(f"environment variable {name} is not set (referenced in config)")

    out = []
    for line in text.splitlines(keepends=True):
        out.append(line if line.lstrip().startswith("#") else _ENV_RE.sub(repl, line))
    return "".join(out)


@dataclass(frozen=True)
class ActiveHours:
    start: time
    end: time

    @classmethod
    def parse(cls, spec: str) -> "ActiveHours":
        try:
            a, b = (s.strip() for s in spec.split("-"))
            return cls(time.fromisoformat(a), time.fromisoformat(b))
        except ValueError as e:
            raise ValueError(f"active_hours must look like '22:00-08:00', got {spec!r}") from e

    def contains(self, t: time) -> bool:
        if self.start <= self.end:
            return self.start <= t < self.end
        return t >= self.start or t < self.end  # window wraps past midnight


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NtfyConfig(_Strict):
    server: str = "https://ntfy.sh"
    topic: str
    token: str | None = None
    wake_priority: int = Field(5, ge=1, le=5)
    notify_priority: int = Field(3, ge=1, le=5)


class PushoverConfig(_Strict):
    app_token: str
    user_key: str
    wake_priority: int = Field(2, ge=-2, le=2)
    notify_priority: int = Field(0, ge=-2, le=2)
    retry: int = Field(30, ge=30)  # emergency: re-alert every N seconds until acknowledged...
    expire: int = Field(1800, le=10800)  # ...for at most N seconds
    sound: str | None = None  # None = the sound chosen in the app
    wake_sound: str | None = "persistent"  # sound for level=wake; a long one (persistent, alien, echo, updown) wakes better
    device: str | None = None


class TelegramBotConfig(_Strict):
    token: str
    chat_id: int


class TwilioConfig(_Strict):
    account_sid: str
    auth_token: str
    from_number: str
    to_number: str
    calls: int = Field(2, ge=1, le=5)  # 2 calls within 15 min trigger Android's "repeat callers" DND exception
    gap_seconds: int = Field(30, ge=5)
    on_notify: bool = False  # also call for level=notify (normally only for wake)


class NotifiersConfig(_Strict):
    ntfy: NtfyConfig | None = None
    pushover: PushoverConfig | None = None
    telegram_bot: TelegramBotConfig | None = None
    twilio: TwilioConfig | None = None

    def enabled(self) -> list[str]:
        return [name for name in type(self).model_fields if getattr(self, name) is not None]


class MatchConfig(_Strict):
    keywords: list[str] = []  # case-insensitive substrings; any one is enough
    regex: str | None = None  # case-insensitive; matching keywords OR regex is enough
    exclude_keywords: list[str] = []  # case-insensitive substrings; any one vetoes the message
    exclude_regex: str | None = None  # a match vetoes the message
    from_users: list[ChatRef] = []  # restrict to these senders
    exclude_users: list[ChatRef] = []  # ignore these senders (e.g. noisy bots)
    topics: list[ChatRef] = []  # forum groups: only these topics (id or title; "General" = 1)
    exclude_topics: list[ChatRef] = []  # forum groups: ignore these topics
    mentions_me: bool = False  # only messages that mention/reply to you
    include_outgoing: bool = False

    @field_validator("regex", "exclude_regex")
    @classmethod
    def _valid_regex(cls, v: str | None) -> str | None:
        if v is not None:
            re.compile(v)
        return v


class RuleConfig(_Strict):
    name: str
    chats: list[ChatRef] = Field(min_length=1)
    match: MatchConfig = MatchConfig()
    level: Level = "notify"
    notifiers: list[str] | None = None  # default: every configured notifier
    cooldown: int = Field(0, ge=0)  # seconds between alerts of this rule
    delay: int = Field(0, ge=0, le=86400)  # hold the alert N seconds; send only if the message then still matches
    active_hours: str | None = None  # e.g. "22:00-08:00" in settings.timezone

    @field_validator("active_hours")
    @classmethod
    def _valid_hours(cls, v: str | None) -> str | None:
        if v is not None:
            ActiveHours.parse(v)
        return v


class Settings(_Strict):
    timezone: str = "UTC"
    poll_interval: int = Field(120, ge=0)  # safety-net polling; 0 disables
    max_message_age: int = Field(900, ge=0)  # 0 disables (live messages only; see catchup_limit)
    catchup_limit: int = Field(500, ge=0)  # after downtime, re-check up to N missed messages per chat; 0 disables
    control_prefix: str = "/ghost"
    heartbeat_url: str | None = None
    heartbeat_interval: int = Field(300, ge=30)
    status_pin: bool = True  # keep a live status message pinned in Saved Messages
    status_interval: int = Field(60, ge=30)  # seconds between refreshes of the pinned status

    @field_validator("timezone")
    @classmethod
    def _valid_tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ValueError(f"unknown timezone {v!r}") from e
        return v


class Config(_Strict):
    settings: Settings = Settings()
    notifiers: NotifiersConfig
    rules: list[RuleConfig] = []

    @model_validator(mode="after")
    def _cross_check(self) -> "Config":
        enabled = set(self.notifiers.enabled())
        if not enabled:
            raise ValueError("configure at least one notifier")
        names = [r.name for r in self.rules]
        if len(names) != len(set(names)):
            raise ValueError("rule names must be unique")
        for r in self.rules:
            unknown = set(r.notifiers or []) - enabled
            if unknown:
                raise ValueError(f"rule {r.name!r} uses notifiers that are not configured: {sorted(unknown)}")
        return self


def load_config(path: str | os.PathLike[str], env: Mapping[str, str] | None = None) -> Config:
    p = Path(path)
    if not p.is_file():
        raise ConfigError(f"config file not found: {p}")
    raw = yaml.safe_load(interpolate_env(p.read_text(), env)) or {}
    try:
        return Config.model_validate(raw)
    except ValidationError as e:
        raise ConfigError(f"invalid config {p}:\n{e}") from e


@dataclass(frozen=True)
class TelegramCreds:
    api_id: int
    api_hash: str
    session: str
    phone: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "TelegramCreds":
        env = os.environ if env is None else env
        missing = [k for k in ("TG_API_ID", "TG_API_HASH") if not env.get(k)]
        if missing:
            raise ConfigError(f"missing environment variables: {', '.join(missing)} (get them at https://my.telegram.org)")
        return cls(
            api_id=int(env["TG_API_ID"]),
            api_hash=env["TG_API_HASH"],
            session=env.get("TG_SESSION") or "/data/ghost",
            phone=env.get("TG_PHONE") or None,
        )
