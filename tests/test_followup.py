from datetime import UTC, datetime, timedelta

from ghost.followup import Tracker, alert_key

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def test_hold_due_release_and_pages():
    t = Tracker()
    t.hold((1, 10, "r"), NOW, NOW + timedelta(seconds=60))
    t.hold((1, 11, "r"), NOW, NOW + timedelta(seconds=30))
    assert t.due(NOW) == []
    assert t.due(NOW + timedelta(seconds=60)) == [(1, 11, "r"), (1, 10, "r")]  # oldest due first
    assert t.release((1, 10, "r")) == NOW and t.release((1, 10, "r")) is None
    t.page((1, 12, "r"), NOW + timedelta(minutes=5))
    assert t.of_message(1, 12) == ([], [(1, 12, "r")])
    t.expire_pages(NOW + timedelta(minutes=5))
    assert not t.paged


def test_snapshot_round_trip_and_forget_rules():
    t = Tracker()
    t.hold((-100, 5, "a"), NOW, NOW + timedelta(seconds=60))
    t.page((-100, 6, "b"), NOW + timedelta(minutes=30))
    u = Tracker()
    u.restore(t.snapshot())
    assert u.held == t.held and u.held_since == t.held_since and u.paged == t.paged
    u.forget_rules({"b"})
    assert not u.held and list(u.paged) == [(-100, 6, "b")]
    assert alert_key(-100, 6) == "ghost_-100_6"
