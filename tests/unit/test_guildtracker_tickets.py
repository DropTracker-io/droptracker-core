"""The "Applications" tab's routes: who gets in, whose Discord id is sent, and
how GuildTracker's refusals come back. No network, no database."""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

import web_api.routes.guildtracker_tickets as gtk
from tests.unit.test_guildtracker_settings import _CM, client, refuse  # noqa: F401  (fixture)
from utils import guildtracker as gt

URL = "/api/v1/groups/42/applications"
PANEL = {"title": "Apply", "channel_id": "10", "types": [{"label": "Join"}]}


@pytest.fixture()
def wired(monkeypatch):
    w = SimpleNamespace(
        flag=True, permitted=True, seen=[], audits=[],
        group=SimpleNamespace(group_id=42, group_name="Clan", guild_id="900"),
        user=SimpleNamespace(user_id=0, discord_id="555"), link=SimpleNamespace(connected=True, guild_id="900"),
        reply=lambda req: httpx.Response(200, json={"enabled": True, "panels": [PANEL], "account_service": "x", "channels": [], "roles": []}))
    s = MagicMock()
    s.get = lambda model, key: w.link
    monkeypatch.setattr(gtk, "current_user_id", lambda: 0)
    monkeypatch.setattr(gtk, "db_session", lambda: _CM(s))

    def gate(_s, uid, gid):
        if not w.permitted:
            gtk.abort_problem(403, "Forbidden")
        return w.group, w.user

    monkeypatch.setattr(gtk, "_gate", gate)
    monkeypatch.setattr(gtk, "_enabled", lambda *_a: w.flag)
    monkeypatch.setattr(gtk, "_audit", lambda _s, user, group, msg, details: w.audits.append((msg, details)))

    def handler(req):
        w.seen.append(req)
        return w.reply(req)

    c = gt.GuildTrackerClient("gt_sk_x", "https://gt.test/api/v1", max_attempts=1,
                              transport=httpx.MockTransport(handler), sleep=lambda _s: None)
    monkeypatch.setattr(gt, "interactive_client", lambda: c)
    return w


async def test_load(client, wired):  # noqa: F811
    out = await (await client.get(URL + "?acting_user=1")).get_json()
    assert out["state"] == "ready" and out["enabled"] and out["panels"] == [PANEL] and out["account_questions"] is True
    assert wired.seen[0].url.params["acting_user"] == "555" and wired.seen[0].url.path == "/api/v1/guilds/900/ticket-panels"
    wired.reply = refuse(403, "not_manager")
    assert (await (await client.get(URL)).get_json())["state"] == "not_manager"
    wired.link.connected = False
    assert (await (await client.get(URL)).get_json())["state"] == "not_connected"


async def test_flag_and_permission_come_first(client, wired, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sys.modules["services"], "application_stats", SimpleNamespace(search=lambda s, q: [{"key": q}]), raising=False)
    assert (await (await client.get(URL + "/stats?q=ehb")).get_json()) == {"stats": [{"key": "ehb"}]}

    async def writes():
        return [(await c).status_code for c in (
            client.post(URL + "/panels", json={"panel": PANEL}), client.put(URL + "/panels/5", json={"panel": PANEL}),
            client.delete(URL + "/panels/5"), client.post(URL + "/panels/5/publish", json={}), client.put(URL + "/enabled", json={"enabled": True}),
            client.get(URL + "/stats"))]

    wired.flag = False
    assert (await (await client.get(URL)).get_json()) == {"available": False}
    assert (await (await client.get(URL + "/available")).get_json()) == {"available": False}
    assert await writes() == [404] * 6
    wired.permitted = False
    assert (await client.get(URL)).status_code == 403 and await writes() == [403] * 6
    assert not wired.seen and not wired.audits


async def test_changes_go_as_the_signed_in_user(client, wired):  # noqa: F811
    await client.post(URL + "/panels", json={"panel": PANEL, "acting_user": "1"})
    await client.put(URL + "/panels/5", json={"panel": PANEL})
    await client.post(URL + "/panels/5/publish", json={})
    await client.delete(URL + "/panels/5")
    await client.put(URL + "/enabled", json={"enabled": False})
    assert [(r.method, r.url.path.split("/guilds/900")[1]) for r in wired.seen] == [
        ("POST", "/ticket-panels"), ("PUT", "/ticket-panels/5"), ("POST", "/ticket-panels/5/publish"),
        ("POST", "/ticket-panels/5/delete"), ("PUT", "/ticket-panels/enabled")]
    assert all(json.loads(r.content)["acting_user"] == "555" for r in wired.seen)
    assert json.loads(wired.seen[0].content)["panel"] == PANEL
    assert [d["change"] for _, d in wired.audits] == ["create", "update", "publish", "delete", "enabled"]


async def test_refusals(client, wired):  # noqa: F811
    for reply, status, code in ((refuse(400, "invalid_settings", "Join: too long"), 422, "invalid_settings"),
                                (refuse(409, "gone", "Gone"), 409, "gone"), (refuse(403, "missing_scope"), 403, "not_allowed"),
                                (refuse(500, "x"), 503, "unavailable")):
        wired.reply = reply
        r = await client.put(URL + "/panels/5", json={"panel": PANEL})
        out = await r.get_json()
        assert (r.status_code, out["code"]) == (status, code)
    assert not wired.audits
    assert (await client.put(URL + "/panels/5", json={"panel": []})).status_code == 400
    assert (await client.put(URL + "/enabled", json={"enabled": "yes"})).status_code == 400
