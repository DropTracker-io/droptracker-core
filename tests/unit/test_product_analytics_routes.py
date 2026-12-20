"""The analytics beacon route (web_api/routes/product_analytics.py).

What must hold: with the flag off nothing is stored and the site is told to
stop ("off") without a user lookup; a signed-out visitor without an id is told
"on" but nothing is stored; only client-declared names are queued; staff-only
rollout works for a superadmin session.
"""
from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

import web_api.routes.product_analytics as route

AID = "0123456789abcdef" * 2


def _real(name):
    import importlib.util
    import os

    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    spec = importlib.util.spec_from_file_location(
        f"_real_{name}", os.path.join(root, "services", f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"_real_{name}"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def env(monkeypatch):
    import services

    real_ff = _real("feature_flags")
    pa = _real("product_analytics")
    monkeypatch.setitem(sys.modules, "services.product_analytics", pa)
    monkeypatch.setattr(services, "product_analytics", pa, raising=False)

    st = SimpleNamespace(user=None, flag=None, lookups=0, tracked=[], admins={0})

    fake_ff = SimpleNamespace(
        snapshot=lambda: {"product_analytics_beacon": st.flag} if st.flag else {},
        evaluate=real_ff.evaluate,
    )
    monkeypatch.setitem(sys.modules, "services.feature_flags", fake_ff)
    monkeypatch.setattr(services, "feature_flags", fake_ff, raising=False)
    monkeypatch.setattr(route, "optional_user_id", lambda: st.user)

    @contextmanager
    def _db():
        yield None

    def _load(s, uid):
        st.lookups += 1
        return SimpleNamespace(user_id=uid, is_superadmin=uid in st.admins)

    monkeypatch.setattr(route, "db_session", _db)
    monkeypatch.setattr(route, "load_user", _load)
    monkeypatch.setattr(route, "_rc", lambda: SimpleNamespace(pipeline=lambda: Pipe()))
    monkeypatch.setattr(pa, "track", lambda name, **kw: st.tracked.append((name, kw)) or True)
    st.FlagState = real_ff.FlagState
    return st


class Pipe:
    def incrby(self, *a):
        return self

    def expire(self, *a):
        return self

    def execute(self):
        return [1, True, 1, True]


@pytest.fixture()
def client():
    import web_api

    return web_api.create_app().test_client()


async def _send(client, events, anon=AID):
    return await client.post("/api/v1/analytics/beacon",
                             data=json.dumps({"events": events, "anon_id": anon}),
                             headers={"content-type": "text/plain"})


PV = {"name": "page_view", "props": {"route": "/players/[id]"}}


@pytest.mark.asyncio
async def test_flag_off_stores_nothing_and_says_off(env, client):
    env.user = 5
    res = await _send(client, [PV])
    assert res.status_code == 204 and res.headers["X-Analytics"] == "off"
    assert env.tracked == [] and env.lookups == 0


@pytest.mark.asyncio
async def test_signed_out_without_id_gets_on_but_nothing_stored(env, client):
    env.flag = env.FlagState(enabled=True)
    res = await _send(client, [PV], anon=None)
    assert res.headers["X-Analytics"] == "on" and env.tracked == []
    res = await _send(client, [PV])
    assert env.tracked[0][0] == "page_view" and env.tracked[0][1]["anon_id"] == AID


@pytest.mark.asyncio
async def test_only_client_names_are_queued(env, client):
    env.flag = env.FlagState(enabled=True)
    env.user = 0                                   # a real account
    await _send(client, [PV, {"name": "group_created"}, {"name": "nope"}, "junk"])
    assert [(n, kw["user_id"], kw["anon_id"]) for n, kw in env.tracked] == [("page_view", 0, None)]


@pytest.mark.asyncio
async def test_staff_rollout_checks_the_user_once(env, client):
    env.flag = env.FlagState(staff=True)
    env.user = 0
    res = await _send(client, [PV])
    assert res.headers["X-Analytics"] == "on" and env.lookups == 1 and len(env.tracked) == 1
    env.user = 9
    res = await _send(client, [PV])
    assert res.headers["X-Analytics"] == "off"
