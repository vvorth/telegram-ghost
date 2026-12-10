from datetime import UTC, datetime, timedelta

from ghost.catchup import MAX_LINES, MissedHit, build_summary, summary_notifiers
from ghost.notifiers import Alert

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def hit(minutes_ago, level="notify", notifiers=None, title="rule · Chat"):
    return MissedHit(NOW - timedelta(minutes=minutes_ago), Alert(title, "alice: server\n down", level, f"u{minutes_ago}"),
                     notifiers)


def test_summary_pages_if_any_hit_would_have():
    a = build_summary([hit(30), hit(50, "wake")], NOW - timedelta(hours=1), NOW, UTC)
    assert a.level == "wake"
    assert a.title == "Missed 2 alerts while down"
    assert "was down 11:00–12:00" in a.body
    assert a.body.index("11:10") < a.body.index("11:30")  # oldest first
    assert "⏰ 11:10 rule · Chat: alice: server down" in a.body
    assert a.url == "u50"
    assert build_summary([hit(5)], None, NOW, UTC).level == "notify"


def test_summary_is_bounded_and_reports_truncation():
    a = build_summary([hit(i) for i in range(MAX_LINES + 5)], None, NOW, UTC, truncated=["Big chat"])
    assert "…and 5 more" in a.body
    assert "Big chat: too many missed messages" in a.body
    assert "restarted at 12:00" in a.body


def test_multi_day_downtime_shows_dates():
    assert "12-30 12:00–01-01 12:00" in build_summary([hit(60)], NOW - timedelta(days=2), NOW, UTC).body


def test_summary_notifiers_union():
    assert summary_notifiers([hit(1, notifiers=["ntfy"]), hit(2, notifiers=["pushover", "ntfy"])]) == ["ntfy", "pushover"]
    assert summary_notifiers([hit(1, notifiers=["ntfy"]), hit(2)]) is None
