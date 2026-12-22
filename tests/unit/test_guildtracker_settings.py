"""The "Discord server" tab's routes: who gets in, whose Discord id is sent,
and how GuildTracker's refusals come back. No network, no database."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

import web_api.routes.guildtracker_settings as gs
from utils import guildtracker as gt

URL = "/api/v1/groups/42/discord-server"


class _CM:
    def __init__(self, s):
        self.s = s

    def __enter__(self):
        return self.s

    def __exit__(self, *exc):
        return False


@pytest.fixture()
def wired(monkeypatch):
    w = SimpleNamespace(
        flag=True, permitted=True, seen=[], audits=[],
        group=SimpleNamespace(group_id=42, group_name="Clan", guild_id="900"),
        user=SimpleNamespace(user_id=0, discord_id="555"),
        link=SimpleNamespace(connected=True, guild_id="900"),
        reply=lambda req: httpx.Response(200, json={"modules": [{"key": "ign"}], "channels": [], "roles": []}),
    )
    s = MagicMock()
    s.get = lambda model, key: w.link
    monkeypatch.setattr(gs, "current_user_id", lambda: 0)
    monkeypatch.setattr(gs, "db_session", lambda: _CM(s))

    def gate(_s, uid, gid):
        if not w.permitted:
            gs.abort_problem(403, "Forbidden")
        return w.group, w.user

    monkeypatch.setattr(gs, "_gate", gate)
    monkeypatch.setattr(gs, "_enabled", lambda *_a: w.flag)
    monkeypatch.setattr(gs, "_audit", lambda _s, user, group, msg, details: w.audits.append(details))

    def handler(req):
        w.seen.append(req)
        return w.reply(req)

    client = gt.GuildTrackerClient("gt_sk_x", "https://gt.test/api/v1", max_attempts=1,
                                   transport=httpx.MockTransport(handler), sleep=lambda _s: None)
    monkeypatch.setattr(gt, "interactive_client", lambda: client)
    return w


@pytest.fixture()
def client():
    import web_api

    return web_api.create_app().test_client()


def refuse(status, code, message="no"):
    return lambda req: httpx.Response(status, json={"error": {"code": code, "message": message}})


async def test_asks_as_the_signed_in_user(client, wired):
    r = await client.get(URL + "?acting_user=1")
    out = await r.get_json()
    assert out["state"] == "ready" and out["modules"] == [{"key": "ign"}]
    assert wired.seen[0].url.params["acting_user"] == "555"
    assert wired.seen[0].url.path == "/api/v1/guilds/900/settings"


async def test_flag_and_permission_come_first(client, wired):
    wired.flag = False
    assert (await (await client.get(URL)).get_json()) == {"available": False}
    assert (await (await client.get(URL + "/available")).get_json()) == {"available": False}
    assert (await client.patch(URL + "/ign", json={"enabled": True})).status_code == 404
    wired.permitted = False
    assert (await client.get(URL)).status_code == 403
    assert (await client.patch(URL + "/ign", json={"enabled": True})).status_code == 403
    assert not wired.seen


@pytest.mark.parametrize("change,state", [
    (lambda w: setattr(w.group, "guild_id", None), "no_server"),
    (lambda w: setattr(w, "link", None), "not_connected"),
    (lambda w: setattr(w.link, "guild_id", "901"), "not_connected"),
    (lambda w: setattr(w.link, "connected", False), "not_connected"),
    (lambda w: setattr(w.user, "discord_id", None), "not_manager"),
], ids=["no-server", "no-link", "other-server", "disconnected", "no-discord"])
async def test_states_known_here_never_call_out(client, wired, change, state):
    change(wired)
    assert (await (await client.get(URL)).get_json())["state"] == state
    r = await client.patch(URL + "/ign", json={"enabled": True})
    assert r.status_code in (403, 409) and (await r.get_json())["code"] == state
    assert not wired.seen


@pytest.mark.parametrize("status,code,state,patch_status", [
    (403, "missing_scope", "not_allowed", 403),
    (403, "not_manager", "not_manager", 403),
    (404, "not_connected", "not_connected", 409),
    (409, "bot_missing", "bot_missing", 409),
    (503, "cannot_verify", "cannot_verify", 503),
    (500, "error", "unavailable", 503),
])
async def test_refusals(client, wired, status, code, state, patch_status):
    wired.reply = refuse(status, code)
    out = await (await client.get(URL)).get_json()
    assert out["state"] == state and out["modules"] == []
    r = await client.patch(URL + "/ign", json={"enabled": True})
    assert r.status_code == patch_status and (await r.get_json())["code"] == state
    assert not wired.audits


async def test_save_forwards_only_known_fields_and_is_logged(client, wired):
    wired.reply = lambda req: httpx.Response(200, json={"key": "ign", "enabled": True, "data": {}, "version": 4})
    r = await client.patch(URL + "/ign", json={"data": {"unique": True}, "version": 3, "acting_user": "1"})
    assert r.status_code == 200 and (await r.get_json())["version"] == 4
    assert json.loads(wired.seen[0].content) == {"acting_user": "555", "data": {"unique": True}, "version": 3}
    assert wired.audits[0]["module"] == "ign" and wired.audits[0]["changed"] == ["unique"]


async def test_validation_message_reaches_the_form(client, wired):
    wired.reply = refuse(400, "invalid_settings", "format: must include {ign}")
    r = await client.patch(URL + "/ign", json={"data": {"format": "x"}})
    assert r.status_code == 422 and (await r.get_json())["detail"] == "format: must include {ign}"
    wired.reply = refuse(409, "stale", "changed somewhere else")
    r = await client.patch(URL + "/ign", json={"enabled": True, "version": 1})
    assert r.status_code == 409 and (await r.get_json())["code"] == "stale"


@pytest.mark.parametrize("module,body", [("ign", {}), ("ign", {"enabled": 1}), ("ign", {"data": []}),
                                         ("IGN", {"enabled": True}), ("ign", {"enabled": True, "version": "3"})])
async def test_bad_requests(client, wired, module, body):
    assert (await client.patch(f"{URL}/{module}", json=body)).status_code == 400
    assert not wired.seen


async def test_a_lost_answer_is_not_reported_as_unchanged(client, wired):
    def boom(req):
        raise httpx.ReadTimeout("slow", request=req)

    wired.reply = boom
    r = await client.patch(URL + "/ign", json={"enabled": True})
    assert r.status_code == 503 and "Reload" in (await r.get_json())["detail"]
    assert len(wired.seen) == 1  # sent once, never repeated
