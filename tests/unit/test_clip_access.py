"""Opening clips from the game without signing in: the link, and what it opens."""
from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest
from quart import Quart

from db import clip_access as ca
from db import player_clips as pc
from tests.unit.test_player_clips import DROP, join, player, raw, root, s, web  # noqa: F401 (fixtures)

URL = "/api/v1/me/clips"


class Redis:
    """The few commands the link uses."""

    def __init__(self):
        self.held, self.left = {}, {}

    def set(self, key, value, ex):
        self.held[key], self.left[key] = value.encode(), ex

    def get(self, key):
        return self.held.get(key)

    def delete(self, key):
        return self.held.pop(key, None) is not None

    def keys(self):
        return list(self.held)

    def ttl(self, key):
        return self.left[key]

    def pipeline(self, transaction):
        assert transaction, "two visits at once must not both get in"
        done, outer = [], self

        class Pipe:
            def get(self, key):
                done.append(outer.get(key))

            def delete(self, key):
                done.append(outer.delete(key))

            def execute(self):
                return done

        return Pipe()


@pytest.fixture
def rc():
    return Redis()


@pytest.fixture
def site(web, rc, monkeypatch):  # noqa: F811
    """The website's API with nobody signed in, until ``viewer.id`` is set."""
    import web_api.routes.player_clips as routes
    from web_api.common import abort_problem

    client, viewer = web
    viewer.id = None
    monkeypatch.setattr(routes, "_redis", lambda: rc)
    monkeypatch.setattr(routes, "optional_user_id", lambda: viewer.id)
    monkeypatch.setattr(routes, "current_user_id",
                        lambda: viewer.id if viewer.id is not None else abort_problem(401, "Sign in", ""))
    return client, viewer


async def follow(client, rc, player_id):
    r = await client.post("/api/v1/clips/link", json={"code": ca.issue_code(rc, player_id)})
    assert r.status_code == 200
    return {"Cookie": f"{ca.COOKIE}={(await r.get_json())['token']}"}


def test_a_code_works_once_and_not_for_long(rc):
    code = ca.issue_code(rc, 0)
    assert code not in "".join(rc.keys()), "a look at Redis gives no working code"
    assert 0 < rc.ttl(rc.keys()[0]) <= ca.CODE_SECONDS
    token = ca.redeem(rc, code)
    assert ca.guest_player(rc, token) == 0, "player 0 is a player too"
    assert ca.redeem(rc, code) is None
    assert ca.redeem(rc, token) is None and ca.guest_player(rc, code) is None
    assert 0 < rc.ttl(rc.keys()[0]) <= ca.GUEST_SECONDS
    for junk in (None, 5, "", "x", "*" * 32, ["a"]):
        assert ca.redeem(rc, junk) is None and ca.guest_player(rc, junk) is None


async def test_an_unclaimed_player_sees_plays_and_deletes_their_clips(root, s, rc, site):  # noqa: F811
    client, _viewer = site
    join(s, 3, 77)
    mine = pc.store_clip(s, player(s, 3), raw([DROP]), custom=False)
    other = pc.store_clip(s, player(s, 2), raw([DROP]), custom=False)
    assert (await client.get(URL + "/library")).status_code == 401
    guest = await follow(client, rc, 3)
    body = await (await client.get(URL + "/library", headers=guest)).get_json()
    assert [(c["id"], c["can_delete"]) for c in body["clips"]] == [(mine, True)]
    assert body["signed_in"] is False
    assert body["game_account"] == {"player_id": 3, "player_name": "Nobody's", "can_save": True}
    assert (await client.post(f"{URL}/{mine}/open", headers=guest)).status_code == 200
    for method, path in (("GET", ""), ("POST", "/open"), ("GET", "/poster"), ("DELETE", "")):
        assert (await client.open(f"{URL}/{other}{path}", method=method, headers=guest)).status_code == 404
    # The link opens clips, not an account.
    assert (await client.get(URL, headers=guest)).status_code == 401
    assert (await client.get("/api/v1/admin/clips", headers=guest)).status_code == 401
    assert (await client.delete(f"{URL}/{mine}", headers=guest)).status_code == 200


async def test_outside_a_clan_the_page_can_say_so(root, s, rc, site):  # noqa: F811
    client, _viewer = site
    body = await (await client.get(URL + "/library", headers=await follow(client, rc, 3))).get_json()
    assert body["clips"] == [] and body["game_account"]["can_save"] is False


async def test_a_claimed_accounts_clips_can_be_watched_but_not_deleted(root, s, rc, site):  # noqa: F811
    client, viewer = site
    clip = pc.store_clip(s, player(s, 1), raw([DROP]), custom=False)
    guest = await follow(client, rc, 1)
    body = await (await client.get(URL + "/library", headers=guest)).get_json()
    assert [(c["id"], c["can_delete"]) for c in body["clips"]] == [(clip, False)]
    assert (await client.delete(f"{URL}/{clip}", headers=guest)).status_code == 403
    # Signed in as someone else, both come together.
    viewer.id = 7
    theirs = pc.store_clip(s, player(s, 2), raw([DROP]), custom=False)
    body = await (await client.get(URL + "/library", headers=guest)).get_json()
    assert {c["id"]: c["can_delete"] for c in body["clips"]} == {clip: False, theirs: True}
    # An earlier owner's clips stay closed.
    player(s, 1).user_id = 7
    s.commit()
    body = await (await client.get(URL + "/library", headers=guest)).get_json()
    assert [c["id"] for c in body["clips"]] == [theirs]


async def test_the_plugin_needs_the_name_and_the_hash(root, s, rc, monkeypatch):  # noqa: F811
    import quart_rate_limiter

    import api.routes.player_clip as route

    monkeypatch.setattr(route, "get_db_session", lambda: s)
    monkeypatch.setitem(sys.modules, "utils.redis",
                        SimpleNamespace(redis_client=SimpleNamespace(client=rc)))
    app = Quart(__name__)
    quart_rate_limiter.RateLimiter(app)
    app.register_blueprint(route.player_clip_bp)
    client = app.test_client()

    async def ask(**body):
        return await client.post("/player/clips/link", json=body)

    r = await ask(player_name="mine", acc_hash="111")
    assert r.status_code == 201
    assert ca.guest_player(rc, ca.redeem(rc, (await r.get_json())["code"])) == 1
    wrong = [await ask(player_name="Mine", acc_hash="222"), await ask(player_name="Mine", acc_hash="999")]
    assert [r.status_code for r in wrong] == [404, 404]
    assert await wrong[0].get_data() == await wrong[1].get_data(), "neither half can be tested alone"
    for body in ({"player_name": "Mine"}, {"acc_hash": "111"}, {"player_name": "Mine", "acc_hash": "-1"}):
        assert (await ask(**body)).status_code == 422
    assert (await client.post("/player/clips/link", data=b"junk")).status_code == 422


# -- the link in a Discord post ---------------------------------------------- #
async def test_a_discord_link_opens_one_clip_without_names(root, s, web):  # noqa: F811
    client, viewer = web
    viewer.id = None
    clip_id = pc.store_clip(s, player(s, 2), raw([DROP]), custom=False)
    other = pc.store_clip(s, player(s, 1), raw([DROP]), custom=True)
    key = ca.share_key(clip_id)
    assert len(key) == 22 and key == ca.share_key(clip_id) != ca.share_key(other)
    assert (root / "share.key").stat().st_size == 32
    assert (root / "share.key").stat().st_mode & 0o004, "the other service account reads it too"
    url = f"/api/v1/clips/shared/{clip_id}/{key}"

    body = await (await client.get(url)).get_json()
    assert body["state"] == "stored" and "player_id" not in body
    assert body["moments"] == [{"type": "DROP", "name": "Drop: Eternal crystal"}]
    assert (await client.get(url + "/bundle")).status_code == 409
    assert (await (await client.post(url + "/open")).get_json())["state"] == "waiting"
    (root / "2" / f"{clip_id}.bundle.gz").write_bytes(b"\x1f\x8bplay")
    (root / "2" / f"{clip_id}.group.bundle.gz").write_bytes(b"\x1f\x8bnames")
    r = await client.get(url + "/bundle")
    assert await r.get_data() == b"\x1f\x8bplay", "never the version with names"
    assert r.headers["Cache-Control"] == "private, no-store"

    wrong = key[:-1] + ("A" if key[-1] != "A" else "B")
    for path in (f"{clip_id}/{wrong}", f"{other}/{key}", f"{clip_id}/{key[:10]}", f"junk/{key}"):
        for tail, method in (("", "GET"), ("/bundle", "GET"), ("/open", "POST")):
            assert (await client.open(f"/api/v1/clips/shared/{path}{tail}", method=method)).status_code == 404
    assert (await client.get(f"/api/v1/me/clips/{clip_id}")).status_code in (401, 404), "the link signs nobody in"

    from db.models import PlayerClip

    s.delete(s.get(PlayerClip, clip_id))
    s.commit()
    assert (await client.get(url)).status_code == 404, "the link ends with the clip"

