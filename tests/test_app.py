import asyncio
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from ghost.app import Ghost
from ghost.config import Config
from ghost.notifiers import Dispatcher
from ghost.rules import FOREVER, Engine

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def ghost() -> Ghost:
    g = Ghost.__new__(Ghost)  # no Telegram client needed to render
    g.cfg = Config.model_validate({"notifiers": {"ntfy": {"topic": "x"}}})
    g.tz = ZoneInfo("UTC")
    g.engine = Engine([], g.tz)
    g.dispatcher = Dispatcher({"ntfy": None})  # type: ignore[dict-item]
    g.watched, g.alerts_sent, g.last_alert_short = {1, 2}, 3, "11:58 prod · Alerts"
    g._pin_lock = asyncio.Lock()
    return g


def test_pin_shows_state():
    g = ghost()
    assert g.render_pin(NOW).startswith("👻 telegram-ghost · 🟢 armed")
    assert "alerts: 3 · last: 11:58 prod · Alerts" in g.render_pin(NOW)
    assert "updated 2026-01-01 12:00" in g.render_pin(NOW)
    g.engine.disarmed_until = FOREVER
    assert "🟡 paging DISARMED until re-armed" in g.render_pin(NOW)
    g.engine.paused_until = NOW + timedelta(hours=1)
    assert "⏸ PAUSED until 2026-01-01 13:00" in g.render_pin(NOW)  # pause wins over disarm
    assert "⚫ STOPPED" in g.render_pin(NOW, stopped=True)
