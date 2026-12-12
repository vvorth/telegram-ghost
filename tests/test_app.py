import asyncio
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from ghost.app import Ghost
from ghost.config import Config
from ghost.notifiers import Dispatcher
from ghost.followup import Tracker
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
    g.tracker, g.rules_by_name = Tracker(), {}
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

    async def get_messages(self, chat_id, min_id=0, limit=1, ids=None):
        if ids is not None:
            by_id = {m.id: m for m in self.msgs if m.chat_id == chat_id}
            return [by_id.get(i) for i in ids]
        return sorted((m for m in self.msgs if m.id > min_id), key=lambda m: -m.id)[:limit]


class FakeDispatcher:
    notifiers = {"ntfy": None}

    def __init__(self):
        self.sent, self.cancelled = [], []

    async def send(self, alert, only=None):
        self.sent.append(alert)
        return {"ntfy": None}

    async def cancel(self, key):
        self.cancelled.append(key)
        return ["ntfy"]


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


# ---------------------------------------------------------------- delayed alerts and live pages

def delayed_ghost(tmp_path, msgs, delay=60):
    from ghost.config import RuleConfig
    from ghost.rules import CompiledRule

    g = ghost()
    g.cfg = Config.model_validate({"notifiers": {"pushover": {"app_token": "a", "user_key": "u"}}})
    g.cfg.settings.status_pin = False
    g.state_path = tmp_path / "state.json"
    g.client = FakeClient(msgs)
    g.dispatcher = FakeDispatcher()
    rule = CompiledRule(RuleConfig(name="soc", chats=[100], level="wake", delay=delay, cooldown=600,
                                   match={"regex": "STATUS: NEW", "exclude_regex": "verdict: (?!none)"}),
                        frozenset([100]))
    g.engine.rules, g.rules_by_name = [rule], {"soc": rule}
    g.watched, g.cursors, g.forums, g.saved_cursors = {100}, {}, {}, {}
    g.alerts_sent, g.last_alert, g.status_msg_id = 0, None, None
    return g, rule


class Edit:
    def __init__(self, message):
        self.message = message


def test_delayed_alert_fires_only_if_unchanged(tmp_path):
    m = FakeMsg(1, "HIGH · STATUS: NEW\nsomething happened", datetime.now(UTC))
    g, _ = delayed_ghost(tmp_path, [m])

    async def go():
        await g._process(m)
        assert g.dispatcher.sent == [] and len(g.tracker.held) == 1
        m.raw_text += "\nHistory:\n• assignee changed"  # automatic edit: still NEW, keeps holding
        await g._on_edit(Edit(m))
        assert len(g.tracker.held) == 1
        await g._fire_held(list(g.tracker.held))
    asyncio.run(go())
    [alert] = g.dispatcher.sent
    assert alert.level == "wake" and "assignee changed" in alert.body  # sent with the current text
    assert alert.key == "ghost_100_1" and list(g.tracker.paged) == [(100, 1, "soc")]


def test_taking_the_alert_cancels_it_before_and_after_paging(tmp_path):
    a = FakeMsg(1, "STATUS: NEW", datetime.now(UTC))
    b = FakeMsg(2, "STATUS: NEW\nverdict: none", datetime.now(UTC))
    c = FakeMsg(3, "STATUS: NEW", datetime.now(UTC))
    g, rule = delayed_ghost(tmp_path, [a, b, c])
    rule.cfg.cooldown = 0

    async def go():
        for m in (a, b, c):
            await g._process(m)
        assert len(g.tracker.held) == 3
        a.raw_text = "STATUS: IN PROGRESS"  # someone took it: the edit event cancels at once
        await g._on_edit(Edit(a))
        assert (100, 1, "soc") not in g.tracker.held
        b.raw_text = "STATUS: NEW\nverdict: true positive"  # the edit event was lost: re-read when due
        await g._fire_held(list(g.tracker.held))
    asyncio.run(go())
    assert [x.key for x in g.dispatcher.sent] == ["ghost_100_3"]  # only the untouched one pages
    assert not g.tracker.held


def test_cancelled_hold_does_not_start_cooldown_and_page_is_stopped(tmp_path):
    a = FakeMsg(1, "STATUS: NEW", datetime.now(UTC))
    b = FakeMsg(2, "STATUS: NEW", datetime.now(UTC))
    g, _ = delayed_ghost(tmp_path, [a, b])

    async def go():
        await g._process(a)
        a.raw_text = "resolved"
        await g._on_edit(Edit(a))
        await g._process(b)  # not blocked by the 600 s cooldown of the cancelled alert
        await g._fire_held(list(g.tracker.held))
        assert [x.key for x in g.dispatcher.sent] == ["ghost_100_2"]
        b.raw_text = "STATUS: IN PROGRESS"  # taken while the page is repeating
        await g._recheck([], list(g.tracker.paged), await g._fetch(list(g.tracker.paged)))
    asyncio.run(go())
    assert g.dispatcher.cancelled == ["ghost_100_2"] and not g.tracker.paged


def test_held_alerts_survive_restart(tmp_path):
    m = FakeMsg(1, "STATUS: NEW", datetime.now(UTC))
    g, _ = delayed_ghost(tmp_path, [m])
    asyncio.run(g._process(m))
    h, _ = delayed_ghost(tmp_path, [m])
    import json
    h.tracker.restore(json.loads(g.state_path.read_text()))
    assert list(h.tracker.held) == [(100, 1, "soc")]


def test_catch_up_holds_young_messages_and_summarizes_old_ones(tmp_path):
    now = datetime.now(UTC)
    old = FakeMsg(2, "STATUS: NEW", now - timedelta(minutes=30))
    taken = FakeMsg(3, "STATUS: IN PROGRESS", now - timedelta(minutes=20))  # edited while we were down
    young = FakeMsg(4, "STATUS: NEW", now - timedelta(seconds=10))
    g, _ = delayed_ghost(tmp_path, [old, taken, young], delay=60)
    g.engine.rules[0].cfg.cooldown = 0
    g.saved_cursors, g.down_since = {100: 1}, now - timedelta(hours=1)
    asyncio.run(g._init_cursors())
    [summary] = g.dispatcher.sent
    assert summary.title == "Missed 1 alert while down"
    assert list(g.tracker.held) == [(100, 4, "soc")]
