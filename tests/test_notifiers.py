import asyncio
import json
from urllib.parse import parse_qs

import httpx

from ghost.config import NotifiersConfig
from ghost.notifiers import Alert, Dispatcher, build_notifiers


def run_with(handler, cfg, alert, **kw):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await Dispatcher(build_notifiers(NotifiersConfig.model_validate(cfg), http), **kw).send(alert)
    return asyncio.run(go())


def test_ntfy_and_pushover_wake_payloads():
    seen = {}

    def handler(req: httpx.Request):
        seen[req.url.host] = req
        return httpx.Response(200, json={})

    cfg = {"ntfy": {"topic": "t", "token": "tk"},
           "pushover": {"app_token": "a", "user_key": "u", "wake_sound": "persistent", "sound": "bike"}}
    res = run_with(handler, cfg, Alert("title", "body", "wake", "https://t.me/x/1"))
    assert res == {"ntfy": None, "pushover": None}

    ntfy = json.loads(seen["ntfy.sh"].content)
    assert ntfy["priority"] == 5 and ntfy["topic"] == "t" and ntfy["click"] == "https://t.me/x/1"
    assert seen["ntfy.sh"].headers["authorization"] == "Bearer tk"

    po = parse_qs(seen["api.pushover.net"].content.decode())
    assert po["priority"] == ["2"] and po["retry"] == ["30"] and po["expire"] == ["1800"]
    assert po["sound"] == ["persistent"]

    run_with(handler, cfg, Alert("title", "body", "notify"))
    assert parse_qs(seen["api.pushover.net"].content.decode())["sound"] == ["bike"]


def test_failure_is_reported_without_url_and_retried():
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(401, text="unauthorized")

    res = run_with(handler, {"telegram_bot": {"token": "SECRET", "chat_id": 1}},
                   Alert("t", "b", "notify"), attempts=2, backoff=0)
    assert len(calls) == 2
    assert res["telegram_bot"].startswith("HTTP 401") and "SECRET" not in res["telegram_bot"]


def test_twilio_skips_notify_level():
    res = run_with(lambda r: httpx.Response(500),
                   {"twilio": {"account_sid": "s", "auth_token": "t", "from_number": "+1", "to_number": "+2"}},
                   Alert("t", "b", "notify"))
    assert res == {"twilio": None}


def test_pushover_pages_are_tagged_and_cancellable():
    reqs = []

    def handler(req: httpx.Request):
        reqs.append(req)
        if "cancel_by_tag" in req.url.path:
            return httpx.Response(200, json={"status": 1, "canceled": 1})
        return httpx.Response(200, json={"status": 1, "receipt": "r"})

    cfg = {"pushover": {"app_token": "a", "user_key": "u"}, "ntfy": {"topic": "t"}}

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            d = Dispatcher(build_notifiers(NotifiersConfig.model_validate(cfg), http))
            await d.send(Alert("t", "b", "wake", key="ghost_-100_5"))
            return await d.cancel("ghost_-100_5")

    assert asyncio.run(go()) == ["pushover"]  # ntfy has nothing to cancel
    sent = parse_qs(next(r for r in reqs if r.url.path == "/1/messages.json").content.decode())
    assert sent["tags"] == ["ghost_-100_5"]
    cancel = reqs[-1]
    assert cancel.url.path == "/1/receipts/cancel_by_tag/ghost_-100_5.json"
    assert parse_qs(cancel.content.decode()) == {"token": ["a"]}
