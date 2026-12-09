import pytest

from ghost.config import ActiveHours, ConfigError, Config, interpolate_env, load_config


def test_interpolate_env():
    env = {"A": "1", "EMPTY": ""}
    assert interpolate_env("x: ${A}\ny: ${B:-dflt}\nz: ${EMPTY:-d2}", env) == "x: 1\ny: dflt\nz: d2"


def test_interpolate_missing_raises_but_comments_are_skipped():
    assert interpolate_env("  # token: ${NOPE}\n", {}) == "  # token: ${NOPE}\n"
    with pytest.raises(ConfigError, match="NOPE"):
        interpolate_env("token: ${NOPE}", {})


def test_active_hours_wraps_midnight():
    from datetime import time

    h = ActiveHours.parse("22:00-08:00")
    assert h.contains(time(23, 0)) and h.contains(time(3, 0))
    assert not h.contains(time(12, 0)) and not h.contains(time(8, 0))
    day = ActiveHours.parse("09:00-17:30")
    assert day.contains(time(9, 0)) and not day.contains(time(17, 30))


def test_rule_with_unconfigured_notifier_rejected():
    with pytest.raises(ValueError, match="pushover"):
        Config.model_validate({
            "notifiers": {"ntfy": {"topic": "t"}},
            "rules": [{"name": "r", "chats": [1], "notifiers": ["pushover"]}],
        })


def test_unknown_keys_rejected():
    with pytest.raises(ValueError):
        Config.model_validate({"notifiers": {"ntfy": {"topic": "t", "tpoic": "x"}}})


def test_example_config_loads():
    cfg = load_config("config.example.yaml", {"PUSHOVER_APP_TOKEN": "a", "PUSHOVER_USER_KEY": "u"})
    assert cfg.notifiers.enabled() == ["pushover"]
    assert [r.name for r in cfg.rules] == ["prod-alerts", "mentioned-at-night", "oncall-topic", "boss-in-team-chat"]
