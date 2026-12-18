"""utils/guildtracker.py: error mapping, retries, breaker, ids, paging.
No network: every call goes through an httpx.MockTransport."""
import json

import httpx
import pytest

from utils import guildtracker as gt


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.slept = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


def make(handler, **kw):
    clock = Clock()
    c = gt.GuildTrackerClient("gt_sk_secret", "https://gt.test/api/v1",
                              transport=httpx.MockTransport(handler),
                              sleep=clock.sleep, clock=clock, **kw)
    return c, clock


def err(status, code, message="nope", headers=None):
    return httpx.Response(status, json={"error": {"code": code, "message": message}}, headers=headers)


def test_sends_bearer_and_parses_json():
    seen = {}

    def h(req):
        seen["auth"] = req.headers.get("authorization")
        seen["url"] = str(req.url)
        return httpx.Response(200, json={"id": "1", "name": "DropTracker", "scopes": ["ign.read"]})

    c, _ = make(h)
    assert c.whoami()["id"] == "1"
    assert seen["auth"] == "Bearer gt_sk_secret"
    assert seen["url"] == "https://gt.test/api/v1/app"


def test_key_never_in_repr_or_errors():
    c, _ = make(lambda req: err(400, "invalid_request", "bad"))
    assert "gt_sk_secret" not in repr(c)
    with pytest.raises(gt.GuildTrackerError) as e:
        c.whoami()
    assert "gt_sk_secret" not in str(e.value)


def test_not_configured_raises_without_calling():
    calls = []
    c = gt.GuildTrackerClient("", "https://gt.test/api/v1",
                              transport=httpx.MockTransport(lambda r: calls.append(r)))
    assert not c.configured
    with pytest.raises(gt.NotConfigured):
        c.whoami()
    assert calls == []


def test_404_on_guild_path_is_not_connected():
    c, _ = make(lambda req: err(404, "not_found", "Server not found."))
    with pytest.raises(gt.NotConnected) as e:
        c.guild(123)
    assert e.value.status == 404 and e.value.code == "not_found"


def test_missing_scope_is_typed():
    c, _ = make(lambda req: err(403, "missing_scope"))
    with pytest.raises(gt.MissingScope):
        c.voice_totals("1")


@pytest.mark.parametrize("code", ["ign_off", "member_owned", "name_taken", "blocked_name"])
def test_put_errors_carry_code_and_are_not_retried(code):
    calls = []

    def h(req):
        calls.append(req)
        return err(409 if code != "blocked_name" else 422, code)

    c, _ = make(h)
    with pytest.raises(gt.GuildTrackerError) as e:
        c.put_ign(1, 2, "Zezima")
    assert e.value.code == code
    assert len(calls) == 1
    assert c.breaker.count == 0


def test_ids_are_strings_and_zero_is_valid():
    seen = {}

    def h(req):
        seen["path"] = req.url.path
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"user_id": "0", "ign": "A", "alts": [], "changed": True})

    c, _ = make(h)
    c.put_ign(111, 0, "A", ["B"])
    assert seen["path"] == "/api/v1/guilds/111/igns/0"
    assert seen["body"] == {"ign": "A", "alts": ["B"]}
    with pytest.raises(ValueError):
        gt.sid(None)


def test_retries_429_then_succeeds_honouring_retry_after():
    n = {"i": 0}

    def h(req):
        n["i"] += 1
        if n["i"] < 3:
            return err(429, "rate_limited", headers={"Retry-After": "2"})
        return httpx.Response(200, json={"id": "1"})

    c, clock = make(h)
    assert c.whoami() == {"id": "1"}
    assert clock.slept.count(2.0) == 2
    assert c.stats["rate_limited"] == 2


def test_retries_network_errors_then_gives_up_and_feeds_breaker():
    def h(req):
        raise httpx.ConnectError("boom", request=req)

    c, _ = make(h, max_attempts=2)
    for _ in range(gt.BREAKER_FAILURES):
        with pytest.raises(gt.GuildTrackerError) as e:
            c.whoami()
        assert e.value.status == 0
    with pytest.raises(gt.BreakerOpen):
        c.whoami()
    assert c.breaker.trips == 1


def test_breaker_closes_after_cooldown():
    state = {"down": True}

    def h(req):
        if state["down"]:
            return httpx.Response(503, text="down")
        return httpx.Response(200, json={"id": "1"})

    c, clock = make(h, max_attempts=1)
    for _ in range(gt.BREAKER_FAILURES):
        with pytest.raises(gt.GuildTrackerError):
            c.whoami()
    with pytest.raises(gt.BreakerOpen):
        c.whoami()
    clock.t += gt.BREAKER_SECONDS + 1
    state["down"] = False
    assert c.whoami() == {"id": "1"}


def test_paging_follows_next():
    pages = {
        None: {"data": [{"id": "1"}, {"id": "2"}], "next": "2"},
        "2": {"data": [{"id": "3"}], "next": None},
    }

    def h(req):
        return httpx.Response(200, json=pages[req.url.params.get("after")])

    c, _ = make(h)
    assert [g["id"] for g in c.guilds()] == ["1", "2", "3"]


def test_events_cursor_and_types():
    seen = {}

    def h(req):
        seen.update(dict(req.url.params))
        return httpx.Response(200, json={"data": [{"id": "5"}], "next": "5", "has_more": True})

    c, _ = make(h)
    page = c.events("0")
    assert page == {"data": [{"id": "5"}], "next": "5", "has_more": True}
    assert seen["after"] == "0" and seen["limit"] == "500"
    assert seen["types"].split(",") == list(gt.EVENT_TYPES)


def test_events_missing_next_keeps_cursor():
    c, _ = make(lambda req: httpx.Response(200, json={"data": [], "has_more": False}))
    assert c.events("42")["next"] == "42"


def test_token_bucket_waits_when_empty():
    clock = Clock()
    b = gt.TokenBucket(10, 2, clock=clock, sleep=clock.sleep)
    b.take(); b.take(); b.take()
    assert clock.slept and abs(sum(clock.slept) - 0.1) < 1e-6
