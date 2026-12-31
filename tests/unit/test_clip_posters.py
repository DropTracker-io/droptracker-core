"""Preview pictures of clips: who draws them, when a machine is started, and who may see them."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from quart import Quart

from db import clip_posters as cp
from db import clip_videos as cv
from db import player_clips as pc
from db.models import PlayerClip
from tests.unit.test_clip_videos import NOW, setup, upload  # noqa: F401 (fixture)
from tests.unit.test_player_clips import DROP, player, raw, root, s, web  # noqa: F401 (fixtures)

JPEG = b"\xff\xd8\xff" + b"x" * 50


@pytest.fixture(autouse=True)
def on(setup, root, monkeypatch):  # noqa: F811
    switch(root, posters=True)
    monkeypatch.setattr(cv, "_next_poster", cv.datetime.min)


def switch(root, **change):  # noqa: F811
    (root / "render.json").write_text(json.dumps({**cv.config(), **change}))


def poster(s, clip_id):  # noqa: F811
    s.expire_all()
    return s.get(PlayerClip, clip_id).poster


def test_the_newest_clip_is_drawn_first_and_kept(root, s):  # noqa: F811
    old = pc.store_clip(s, player(s, 1), raw([DROP]), custom=False, now=NOW - timedelta(days=3))
    new = upload(s)
    assert cp.claim(s, NOW) == {"id": new, "at": 15600, "max_bytes": cp.MAX_BYTES}
    assert cp.source(s, new) == str(root / "1" / f"{new}.json.gz")
    assert cp.source(s, old) is None, "only the clip it was given"
    cp.finish(s, new, JPEG, NOW)
    assert poster(s, new) == "done" and (root / "1" / f"{new}.jpg").read_bytes() == JPEG
    assert cp.claim(s, NOW)["id"] == old, "clips from before there were pictures get one too"
    pc.prune(now=4e9)
    assert (root / "1" / f"{new}.jpg").exists(), "it is not made again, so it stays"
    pc.delete_files(1, new)
    assert not (root / "1" / f"{new}.jpg").exists()


@pytest.mark.parametrize("moments, before, after, at", [
    ([DROP], 15000, 5000, 15600), ([["DROP", "x", "g", 4900]], 15000, 5000, 20000),
    ([], 15000, 5000, 15000), ([], 1000, 99000, 50000)])
def test_which_moment_is_drawn(tmp_path, moments, before, after, at):
    path = tmp_path / "clip.json.gz"
    path.write_bytes(raw(moments, before=before, after=after))
    assert cp.picture_at(str(path)) == at


def test_an_unreadable_recording_is_drawn_from_its_start(tmp_path):
    (tmp_path / "junk").write_bytes(b"junk")
    assert cp.picture_at(str(tmp_path / "junk")) == cp.picture_at(str(tmp_path / "gone")) == 0


def test_two_tries_and_a_silent_machine(root, s):  # noqa: F811
    clip_id = upload(s)
    assert cp.claim(s, NOW)
    assert cp.claim(s, NOW + cp.STUCK) is None, "someone is on it"
    later = NOW + cp.STUCK * 2
    assert cp.claim(s, later)["id"] == clip_id
    cp.failed(s, clip_id, later)
    assert poster(s, clip_id) == "failed" and cp.claim(s, later) is None
    lost = upload(s)
    for i in range(1, 3):
        assert cp.claim(s, later + cp.STUCK * 2 * i)["id"] == lost
    assert cp.claim(s, later + cp.STUCK * 6) is None
    assert poster(s, lost) == "failed"


def test_what_is_not_a_picture_is_refused(root, s):  # noqa: F811
    clip_id = upload(s)
    with pytest.raises(pc.ClipError) as e:
        cp.finish(s, clip_id, JPEG)
    assert e.value.status == 404, "not claimed"
    cp.claim(s, NOW)
    for data, status in ((b"<svg>", 422), (JPEG + b"x" * cp.MAX_BYTES, 413)):
        with pytest.raises(pc.ClipError) as e:
            cp.finish(s, clip_id, data)
        assert e.value.status == status


def test_a_clip_deleted_meanwhile_leaves_nothing(root, s, monkeypatch):  # noqa: F811
    clip_id = upload(s)
    cp.claim(s, NOW)
    write = pc._write

    def slow(path, data):
        write(path, data)
        s.query(PlayerClip).delete()

    monkeypatch.setattr(pc, "_write", slow)
    with pytest.raises(pc.ClipError):
        cp.finish(s, clip_id, JPEG, NOW)
    assert not (root / "1" / f"{clip_id}.jpg").exists()


def test_when_a_machine_is_started(root, s, monkeypatch):  # noqa: F811
    calls, clock = [], {"now": NOW}
    monkeypatch.setattr(cv, "utcnow", lambda: clock["now"])
    monkeypatch.setattr(cv, "_fly", lambda cfg, path, post=False: calls.append(path) if post else [])

    def starts(after):
        calls.clear()
        clock["now"] = NOW + after
        cv.tick(s)
        return calls

    for _ in range(9):
        upload(s)
    assert starts(timedelta()) == [], "new clips wait, so one start does several"
    assert starts(cp.WAIT) == ["/m1/start"], "one machine, however many clips"
    assert starts(cp.WAIT + timedelta(minutes=1)) == []
    assert starts(cp.WAIT + cv.POSTER_WAKE) == ["/m1/start"]
    # Machines whose worker does not know these jobs must not be started for them.
    switch(root, posters=False)
    assert starts(timedelta(hours=1)) == [] and cp.claim(s) is None
    switch(root, posters=True, paused=True)
    assert starts(timedelta(hours=2)) == [] and cp.claim(s) is None


async def test_the_machines_door(root, s, monkeypatch):  # noqa: F811
    import api.routes.clip_render as route

    monkeypatch.setattr(route, "get_db_session", lambda: s)
    app = Quart(__name__)
    app.register_blueprint(route.clip_render_bp)
    client, key = app.test_client(), {"Authorization": "Bearer key"}
    clip_id = upload(s)
    path = f"/clip-render/poster/{clip_id}"
    for method, at in (("GET", path), ("POST", path)):
        assert (await client.open(at, method=method)).status_code == 404
        assert (await client.open(at, method=method, headers=key)).status_code == 404  # Not claimed.
    assert (await client.get("/clip-render/next?prepare=1", headers=key)).status_code == 204, "an older worker"
    ask = "/clip-render/next?prepare=1&poster=1"
    pc.queue_conversion(1, clip_id)
    assert (await (await client.get(ask, headers=key)).get_json())["kind"] == "prepare", "people wait for that"
    assert (await (await client.get(ask, headers=key)).get_json())["kind"] == "poster"
    assert await (await client.get(path, headers=key)).get_data() == (root / "1" / f"{clip_id}.json.gz").read_bytes()
    assert (await client.post(path + "/failed", headers=key, data=b"no")).status_code == 200
    assert (await client.get(ask, headers=key)).status_code == 200
    assert (await client.post(path, headers=key, data=b"junk")).status_code == 422
    assert (await client.post(path, headers=key, data=JPEG)).status_code == 200
    assert (await client.post(path, headers=key, data=JPEG)).status_code == 404


async def test_the_library_holds_all_of_my_accounts_and_nobody_elses(root, s, web):  # noqa: F811
    client, viewer = web
    player(s, 3).user_id = 0  # A second account.
    s.commit()
    one = pc.store_clip(s, player(s, 1), raw([DROP]), custom=False, now=NOW)
    two = pc.store_clip(s, player(s, 3), raw(), custom=True, now=NOW + timedelta(minutes=1))
    pc.store_clip(s, player(s, 2), raw([DROP]), custom=False, now=NOW - timedelta(minutes=1))
    url = "/api/v1/me/clips/library"
    r = await client.get(url)
    body = await r.get_json()
    assert r.headers["Cache-Control"] == "private, no-store"
    assert [(c["id"], c["player_id"], c["poster"]) for c in body["clips"]] == [(two, 3, "waiting"), (one, 1, "waiting")]
    assert {a["player_name"] for a in body["accounts"]} == {"Mine", "Nobody's"}

    picture = f"/api/v1/me/clips/{one}/poster"
    assert (await client.get(picture)).status_code == 404
    cp.claim(s, NOW)
    cp.claim(s, NOW)
    cp.finish(s, one, JPEG, NOW)
    r = await client.get(picture)
    assert await r.get_data() == JPEG and r.headers["Content-Type"] == "image/jpeg"
    assert r.headers["Cache-Control"].startswith("private")
    assert [c["poster"] for c in (await (await client.get(url)).get_json())["clips"]] == ["waiting", "ready"]
    switch(root, posters=False)
    assert [c["poster"] for c in (await (await client.get(url)).get_json())["clips"]] == ["none", "ready"]

    viewer.id = 7
    assert (await client.get(picture)).status_code == 404
    assert one not in str(await (await client.get(url)).get_json())
    # Whoever claims the account next does not inherit its clips.
    player(s, 1).user_id = 7
    s.commit()
    assert one not in str(await (await client.get(url)).get_json())
    viewer.id = 0
    assert one not in str(await (await client.get(url)).get_json())
    assert (await client.get(picture)).status_code == 404
