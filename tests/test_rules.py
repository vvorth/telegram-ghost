from datetime import UTC, datetime, timedelta

import pytest

from ghost.config import RuleConfig
from ghost.rules import CompiledRule, Engine, MessageView, parse_duration

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def msg(text="hello", chat=100, mid=1, sender=7, **kw):
    return MessageView(chat_id=chat, msg_id=mid, text=text, sender_id=sender, date=kw.pop("date", NOW), **kw)


def rule(chats=(100,), users=(), **cfg):
    return CompiledRule(RuleConfig(name=cfg.pop("name", "r"), chats=list(chats), **cfg), frozenset(chats), frozenset(users))


def engine(*rules, max_age=900):
    return Engine(list(rules), UTC, max_age)


def test_parse_duration():
    assert parse_duration("90s") == timedelta(seconds=90)
    assert parse_duration("2h") == timedelta(hours=2)
    assert parse_duration("15") == timedelta(minutes=15)
    with pytest.raises(ValueError):
        parse_duration("soon")


def test_keywords_and_regex():
    r = rule(match={"keywords": ["Outage"], "regex": r"\bp[01]\b"})
    assert r.matches(msg("big OUTAGE now"))
    assert r.matches(msg("this is a P1"))
    assert not r.matches(msg("P2 is fine"))
    assert not r.matches(msg("outage", chat=999))


def test_no_text_conditions_matches_everything_incoming_only():
    r = rule()
    assert r.matches(msg(""))
    assert not r.matches(msg("x", outgoing=True))
    assert rule(match={"include_outgoing": True}).matches(msg("x", outgoing=True))


def test_from_users_and_mentions():
    assert rule(users=(7,)).matches(msg(sender=7))
    assert not rule(users=(7,)).matches(msg(sender=8))
    assert not rule(match={"mentions_me": True}).matches(msg())
    assert rule(match={"mentions_me": True}).matches(msg(mentioned=True))


def test_dedupe_between_stream_and_poller():
    e = engine(rule())
    assert e.evaluate(msg(), NOW)
    assert e.evaluate(msg(), NOW) == []
    assert e.evaluate(msg(mid=2), NOW)


def test_cooldown():
    e = engine(rule(cooldown=60))
    assert e.evaluate(msg(mid=1), NOW)
    assert not e.evaluate(msg(mid=2), NOW + timedelta(seconds=30))
    assert e.evaluate(msg(mid=3), NOW + timedelta(seconds=61))


def test_album_fires_once():
    e = engine(rule())
    assert e.evaluate(msg(mid=1, grouped_id=5), NOW)
    assert not e.evaluate(msg(mid=2, grouped_id=5), NOW)
    assert e.evaluate(msg(mid=3, grouped_id=6), NOW)


def test_max_age_and_pause():
    e = engine(rule())
    assert not e.evaluate(msg(mid=1, date=NOW - timedelta(hours=1)), NOW)
    e.paused_until = NOW + timedelta(minutes=5)
    assert not e.evaluate(msg(mid=2), NOW)
    assert e.evaluate(msg(mid=3), NOW + timedelta(minutes=6))


def test_active_hours():
    e = engine(rule(active_hours="22:00-08:00"))
    assert not e.evaluate(msg(mid=1), NOW)  # noon
    assert e.evaluate(msg(mid=2, date=NOW.replace(hour=23)), NOW.replace(hour=23))
