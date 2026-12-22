"""Answers for clan application questions: what is said, and what is left
for the applicant because we don't know it."""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name, *parts):
    spec = importlib.util.spec_from_file_location(name, ROOT.joinpath(*parts))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


stats = _load("_application_stats_under_test", "services", "application_stats.py")
route = _load("_guildtracker_lookup_under_test", "api", "routes", "guildtracker_lookup.py")

MAXED = {s: 13_034_431 for s in stats._skills()}
MAXED["runecraft"] = MAXED.pop("runecrafting")  # our own spelling


def _texts(out):
    return {k: v["text"] for k, v in out.items()}


def test_full_reading():
    n = len(stats._skills())
    out = stats.from_reading(
        ["total_level", "combat_level", "account_type", "kc:zulrah", "skill:runecrafting", "log_slots", "total_xp"],
        {"skills": MAXED, "activities": {"zulrah": 1234, "collections_logged": 900}, "ranks": {"zulrah": 5}, "account_type": "ironman"})
    assert _texts(out) == {
        "total_level": f"{99 * n:,}", "combat_level": "126", "account_type": "Ironman", "kc:zulrah": "1,234",
        "skill:runecrafting": "99 (13,034,431 XP)", "log_slots": "900", "total_xp": f"{13_034_431 * n:,}"}


def test_unknown_is_never_zero():
    keys = ["total_level", "total_xp", "combat_level", "ehb", "kc:zulrah", "skill:slayer", "account_type", "log_slots"]
    assert stats.from_reading(keys, None) == {}
    some = {"skills": {"attack": 1000}, "activities": {"zulrah": 5}, "ranks": {}}
    assert set(stats.from_reading(keys, some)) == {"kc:zulrah"}
    # Plugin only: a boss it never saw is unknown. On the hiscores it is "too few".
    assert "kc:vorkath" not in stats.from_reading(["kc:vorkath"], some)
    ranked = {**some, "ranks": {"attack": 1}}
    assert stats.from_reading(["kc:vorkath", "kc:not_a_boss"], ranked) == {"kc:vorkath": {"value": 0, "text": stats.NOT_RANKED}}
    assert _texts(stats.from_reading(["total_level"], some, total_level=1500)) == {"total_level": "1,500"}


def test_ehb_needs_the_hiscores():
    counts = {"skills": MAXED, "activities": {"zulrah": 4000}}
    assert "ehb" not in stats.from_reading(["ehb"], {**counts, "ranks": {}})
    assert stats.from_reading(["ehb"], {**counts, "ranks": {"zulrah": 1}})["ehb"]["value"] > 50


def test_keys_are_cleaned():
    assert stats.clean_keys(["ehb", "ehb", 5, "kc:zulrah", "x y", "a:b:c", "K"]) == ["ehb", "kc:zulrah"]
    assert stats.clean_keys("ehb") == [] and len(stats.clean_keys([f"item:{i}" for i in range(99)])) == stats.MAX_KEYS
    assert all(stats.KEY_RE.match(s["key"]) for s in stats.catalogue())
    assert len({s["key"] for s in stats.catalogue()}) == len(stats.catalogue())


def test_search(monkeypatch):
    monkeypatch.setattr(stats, "_log_items", lambda s: {1: "Twisted bow", 2: "Tanzanite fang", 3: "Bow of faerdhinen"})
    keys = lambda q: [s["key"] for s in stats.search(None, q)]  # noqa: E731
    assert keys("bow") == ["item:3", "item:1"]
    assert keys("tob") == ["kc:theatre_of_blood", "kc:theatre_of_blood_hard_mode"]
    assert keys("kril")[0] == "kc:kril_tsutsaroth"
    assert not any(k.startswith("item:") for k in keys(""))


KEY = "gt_sk_test"


def _signed(body: dict, key=KEY, at=None):
    raw = json.dumps(body).encode()
    ts = int(time.time() if at is None else at)
    mac = hmac.new(hashlib.sha256(key.encode()).hexdigest().encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    return raw, {"X-GuildTracker-Signature": f"t={ts},v1={mac}", "Content-Type": "application/json"}


def test_verify():
    raw, h = _signed({"a": 1})
    sig = h["X-GuildTracker-Signature"]
    assert route.verify(raw, sig, KEY)
    assert not route.verify(raw + b" ", sig, KEY) and not route.verify(raw, sig, "other") and not route.verify(raw, sig, "")
    assert not route.verify(raw, "", KEY) and not route.verify(raw, "t=x,v1=y", KEY)
    old, h = _signed({"a": 1}, at=time.time() - 400)
    assert not route.verify(old, h["X-GuildTracker-Signature"], KEY)


@pytest.fixture()
def client(monkeypatch):
    from quart import Quart

    monkeypatch.setenv("GUILDTRACKER_API_KEY", KEY)
    seen = {"refresh": []}

    async def refresh(pid, name, kind, *, now, redis_conn):
        seen["refresh"].append((pid, now))

    async def untracked(name, keys, redis_conn):
        return {"total_level": {"value": 5, "text": "5"}} if name == "New Guy" else None

    def find(s, uid, *, account_id=None, name=None):
        if account_id == "7" or name == "Bob":
            return SimpleNamespace(player_id=7, player_name="Bob", hidden=False), "applicant" if uid == "300" else "someone_else"
        return None, "none"

    monkeypatch.setattr(sys.modules["services"], "application_stats", stats, raising=False)
    monkeypatch.setattr(stats, "refresh", refresh)
    monkeypatch.setattr(stats, "untracked", untracked)
    monkeypatch.setattr(stats, "find_account", find)
    monkeypatch.setattr(stats, "values_for", lambda s, p, keys: {k: {"value": 1, "text": "1"} for k in keys if k != "item:5"})
    monkeypatch.setattr(stats, "accounts_of", lambda s, uid: [{"id": "7", "name": "Bob"}])
    monkeypatch.setattr(route, "_connected", lambda s, gid: gid == "900")
    monkeypatch.setattr(route, "_with_session", lambda fn, *a: fn(SimpleNamespace(get=lambda *_a: None), *a))
    app = Quart(__name__)
    app.register_blueprint(route.guildtracker_lookup_bp)
    c = app.test_client()

    async def ask(body, **kw):
        raw, headers = _signed(body, **kw)
        r = await c.post("/guildtracker/lookup", data=raw, headers=headers)
        return r.status_code, await r.get_json()

    return SimpleNamespace(ask=ask, seen=seen)


async def test_route_refuses(client):
    assert (await client.ask({"op": "accounts", "guild_id": "900", "user_id": "300"}, key="nope"))[0] == 404
    assert (await client.ask({"op": "accounts", "guild_id": "901", "user_id": "300"}))[0] == 403
    assert (await client.ask({"op": "accounts", "guild_id": "900"}))[0] == 400
    assert (await client.ask({"op": "drop_tables", "guild_id": "900", "user_id": "300"}))[0] == 400


async def test_route_answers(client):
    base = {"guild_id": "900", "user_id": "300"}
    assert (await client.ask({**base, "op": "accounts"}))[1] == {"accounts": [{"id": "7", "name": "Bob"}]}
    status, out = await client.ask({**base, "op": "values", "account_id": "7", "stats": ["total_level", "item:5"], "refresh": True})
    assert status == 200 and out["account"]["link"] == "applicant" and out["account"]["url"].endswith("/players/7")
    assert list(out["values"]) == ["total_level"] and len(out["steps"]) == 3 and client.seen["refresh"] == [(7, True)]
    # Log items don't come from the hiscores, so nothing is read there for them.
    await client.ask({**base, "op": "values", "name": "Bob", "stats": ["item:5"]})
    assert len(client.seen["refresh"]) == 1
    out = (await client.ask({**base, "op": "values", "name": "New  Guy", "stats": ["total_level"]}))[1]
    assert out["account"] == {"id": None, "name": "New Guy", "link": "none", "url": None} and out["values"]["total_level"]["text"] == "5"
    out = (await client.ask({**base, "op": "values", "name": "Nobody", "stats": ["total_level"]}))[1]
    assert out["account"] is None and out["values"] == {} and out["steps"]
    assert (await client.ask({**base, "op": "values", "name": "x" * 13, "stats": []}))[1]["account"] is None
