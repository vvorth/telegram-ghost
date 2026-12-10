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


class FakeMsg:
    def __init__(self, mid, text, date, chat_id=100):
        self.id, self.raw_text, self.date, self.chat_id = mid, text, date, chat_id
        self.sender_id, self.out, self.mentioned, self.grouped_id, self.reply_to, self.media = 7, False, False, None, None, None

    async def get_chat(self):
        return None

    async def get_sender(self):
        return None


class FakeClient:
    def __init__(self, msgs):
        self.msgs = msgs

    async def get_messages(self, chat_id, min_id=0, limit=1):
        return sorted((m for m in self.msgs if m.id > min_id), key=lambda m: -m.id)[:limit]


class FakeDispatcher:
    notifiers = {"ntfy": None}

    def __init__(self):
        self.sent = []

    async def send(self, alert, only=None):
        self.sent.append(alert)
        return {"ntfy": None}


def test_catch_up_after_downtime(tmp_path):
    from ghost.rules import CompiledRule
    from ghost.config import RuleConfig

    now = datetime.now(UTC)
    g = ghost()
    g.cfg.settings.status_pin = False
    g.state_path = tmp_path / "state.json"
    g.client = FakeClient([
        FakeMsg(10, "server down", now - timedelta(hours=3)),  # already handled before the downtime
        FakeMsg(11, "server down", now - timedelta(hours=2)),  # during a pause: stays silent
        FakeMsg(12, "all fine", now - timedelta(minutes=50)),  # matches nothing
        FakeMsg(13, "server DOWN again", now - timedelta(minutes=40)),  # after the pause ran out: missed
    ])
    g.dispatcher = FakeDispatcher()
    g.engine.rules = [CompiledRule(RuleConfig(name="prod", chats=[100], level="wake", match={"keywords": ["down"]}),
                                   frozenset([100]))]
    g.engine.paused_until = now - timedelta(hours=1)
    g.watched, g.cursors, g.forums = {100}, {}, {}
    g.saved_cursors, g.down_since = {100: 10}, now - timedelta(hours=3)
    g.alerts_sent, g.last_alert, g.status_msg_id = 0, None, None

    asyncio.run(g._init_cursors())

    [summary] = g.dispatcher.sent
    assert summary.title == "Missed 1 alert while down" and summary.level == "wake"
    assert "server DOWN again" in summary.body and "server down\n" not in summary.body
    assert g.cursors == {100: 13}
    assert '"100": 13' in g.state_path.read_text()  # persisted for the next restart

    g.dispatcher.sent.clear()  # a second restart with nothing new alerts nothing
    g.saved_cursors, g.cursors = {100: 13}, {}
    asyncio.run(g._init_cursors())
    assert g.dispatcher.sent == []
