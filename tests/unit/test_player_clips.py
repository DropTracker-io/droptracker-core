"""Recorder clips: what is accepted, who may open one, and what is cleaned up."""
from __future__ import annotations

import gzip
import json
import os
import zlib
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from quart import Quart
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session as OrmSession
from sqlalchemy.pool import StaticPool

from db import player_clips as pc
from db.models import Player, PlayerClip

T0 = datetime(2026, 12, 28, 12, 0, 0)


def raw(moments=(), before=15000, after=5000, tail=b"") -> bytes:
    head = {"v": 1, "name": "Zezima", "moments": list(moments), "revision": 243, "world": 301,
            "pressed": 99, "before": before, "after": after, "settings": {}, "own": ["Secret name"]}
    return gzip.compress(json.dumps(head, separators=(",", ":")).encode() + tail)


DROP = ["DROP", "Drop: Eternal crystal", "guid-1", 0]


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "CLIP_ROOT", str(tmp_path / "clips"))
    monkeypatch.setattr(pc, "MIN_FREE_BYTES", 0)
    return tmp_path / "clips"


@pytest.fixture
def s():
    engine = create_engine("sqlite://", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    with engine.begin() as c:  # Its generated column is MySQL's own.
        c.execute(text("CREATE TABLE players (" + ", ".join(
            col.name + (" INTEGER PRIMARY KEY" if col.primary_key else "")
            for col in Player.__table__.columns) + ")"))
        c.execute(text("CREATE TABLE user_group_association (id INTEGER PRIMARY KEY, player_id INTEGER, "
                       "user_id INTEGER, group_id INTEGER)"))
    PlayerClip.__table__.create(engine)
    with OrmSession(engine, expire_on_commit=False) as session:
        session.execute(Player.__table__.insert(), [
            {"player_id": 1, "player_name": "Mine", "user_id": 0, "account_hash": "111"},
            {"player_id": 2, "player_name": "Theirs", "user_id": 7, "account_hash": "222"},
            {"player_id": 3, "player_name": "Nobody's", "user_id": None, "account_hash": "333"}])
        session.commit()
        yield session


def player(s, player_id):
    return s.get(Player, player_id)


# -- reading an upload ------------------------------------------------------- #
def test_head_is_read():
    head = pc.read_head(raw([DROP], before=20000, after=6000))
    assert head == {"moments": [["DROP", "Drop: Eternal crystal", "guid-1"]], "seconds": 26}


@pytest.mark.parametrize("data", [
    b"", b"\x1f\x8b", b"not gzip", raw()[:-12], gzip.compress(b"[]"), gzip.compress(b'{"v":1}'),
    gzip.compress(b'{"v":1,"moments":5,"before":1,"after":1}'),
    gzip.compress(b'{"v":1,"moments":[["DROP"]],"before":1,"after":1}'),
    gzip.compress(b'{"v":1,"moments":' + b"[" * 15000),
], ids=range(9))
def test_junk_is_refused(data):
    with pytest.raises(pc.ClipError) as e:
        pc.read_head(data)
    assert e.value.status == 422


def test_a_bomb_is_refused_without_unpacking_it():
    packer = zlib.compressobj(9, zlib.DEFLATED, 31)
    data = packer.compress(raw()[:0] + b'{"v":1,"moments":[],"before":1,"after":1,"x":"')
    for _ in range(60):
        data += packer.compress(b"a" * 1_000_000)
    data += packer.flush()
    assert len(data) < 100_000
    with pytest.raises(pc.ClipError) as e:
        pc.read_head(data)
    assert e.value.status == 413


# -- storing ----------------------------------------------------------------- #
def test_store_keeps_the_file_and_its_owner(root, s):
    data = raw([DROP])
    clip_id = pc.store_clip(s, player(s, 1), data, custom=False)
    clip = s.get(PlayerClip, clip_id)
    assert (clip.player_id, clip.user_id, clip.custom, clip.guid, clip.seconds) == (1, 0, False, "guid-1", 20)
    assert (root / "1" / f"{clip_id}.json.gz").read_bytes() == data
    assert (root / "1").stat().st_mode & 0o777 == 0o777, "two service users share it"
    assert pc.clip_state(1, clip_id)["state"] == "stored"


def join(s, player_id, group_id):
    s.execute(text("INSERT INTO user_group_association (player_id, group_id) VALUES (:p, :g)"),
              {"p": player_id, "g": group_id})
    s.commit()


def test_an_unclaimed_player_needs_a_clan(root, s):
    for shared in (1, 2):  # Everyone is in these.
        join(s, 3, shared)
        with pytest.raises(pc.ClipError) as e:
            pc.store_clip(s, player(s, 3), raw([DROP]), custom=False)
        assert e.value.code == "unclaimed"
    assert s.query(PlayerClip).count() == 0
    join(s, 3, 77)
    clip_id = pc.store_clip(s, player(s, 3), raw([DROP]), custom=False)
    assert s.get(PlayerClip, clip_id).user_id is None
    player(s, 3).user_id = 7
    s.commit()
    assert pc.owned_clip(s, 7, clip_id) is None, "whoever claims the account did not make it"


def test_own_clips_stop_at_the_limit_and_nothing_is_lost(root, s, monkeypatch):
    monkeypatch.setattr(pc, "MAX_CUSTOM", 2)
    for _ in range(2):
        pc.store_clip(s, player(s, 1), raw(), custom=False)  # no moment: the player asked for it
    with pytest.raises(pc.ClipError) as e:
        pc.store_clip(s, player(s, 1), raw([DROP]), custom=True)
    assert e.value.code == "custom_limit"
    assert s.query(PlayerClip).count() == 2
    pc.store_clip(s, player(s, 1), raw([DROP]), custom=False)
    pc.store_clip(s, player(s, 2), raw(), custom=True)


def test_automatic_clips_make_room_but_never_out_of_own_ones(root, s, monkeypatch):
    monkeypatch.setattr(pc, "MAX_AUTOMATIC", 2)
    mine = pc.store_clip(s, player(s, 1), raw(), custom=True, now=T0)
    auto = [pc.store_clip(s, player(s, 1), raw([DROP]), custom=False, now=T0 + timedelta(seconds=i + 1))
            for i in range(3)]
    assert {c.id for c in s.query(PlayerClip)} == {mine, *auto[1:]}
    assert {f.name[:23] for f in (root / "1").iterdir()} == {mine, *auto[1:]}


def test_a_full_disk_is_refused(root, s, monkeypatch):
    monkeypatch.setattr(pc, "MIN_FREE_BYTES", 1 << 62)
    with pytest.raises(pc.ClipError) as e:
        pc.store_clip(s, player(s, 1), raw(), custom=True)
    assert e.value.status == 503


# -- opening ----------------------------------------------------------------- #
def test_only_who_made_it_and_still_owns_the_account(root, s):
    clip_id = pc.store_clip(s, player(s, 1), raw(), custom=True)
    assert pc.owned_clip(s, 0, clip_id).id == clip_id
    assert pc.owned_clip(s, 7, clip_id) is None
    assert pc.owned_clip(s, 0, "../../etc/passwd") is None
    player(s, 1).user_id = 7
    s.commit()
    assert pc.owned_clip(s, 0, clip_id) is None
    assert pc.owned_clip(s, 7, clip_id) is None, "the next owner does not inherit clips"


PLAY = b"\x1f\x8bbundle"


def test_open_convert_play_and_forget(root, s):
    clip = s.get(PlayerClip, pc.store_clip(s, player(s, 1), raw([DROP]), custom=True))
    assert pc.take_conversion() is None
    assert pc.request_conversion(s, clip)["state"] == "waiting"
    assert pc.request_conversion(s, clip)["state"] == "waiting"
    assert pc.waiting_conversions() == 1
    assert pc.conversion_source(clip.id) is None, "nobody was given it yet"

    assert pc.take_conversion() == {"id": clip.id, "group": False, "max_bytes": pc.MAX_BUNDLE_BYTES}
    assert pc.take_conversion() is None and pc.waiting_conversions() == 0
    assert pc.conversion_source(clip.id).endswith(f"{clip.id}.json.gz")
    with pytest.raises(pc.ClipError):
        pc.finish_conversion(clip.id, b"junk", 0)
    pc.finish_conversion(clip.id, PLAY, 1200)
    assert pc.request_conversion(s, clip) == {"state": "ready", "start": 1200, "error": None, "moments": [DROP]}
    assert not list((root / "queue").iterdir()) and not list((root / "claims").iterdir())
    with pytest.raises(pc.ClipError):
        pc.finish_conversion(clip.id, PLAY, 1200)

    bundle = root / "1" / f"{clip.id}.bundle.gz"
    pc.prune(bundle.stat().st_mtime + 6 * 86400)
    assert bundle.exists()
    pc.prune(bundle.stat().st_mtime + 8 * 86400)
    assert pc.clip_state(1, clip.id)["state"] == "stored", "the recording outlives it"
    assert (root / "1" / f"{clip.id}.json.gz").exists()


def test_the_version_with_names_is_made_only_when_asked_for(root, s):
    clip = s.get(PlayerClip, pc.store_clip(s, player(s, 1), raw([DROP]), custom=True))
    pc.queue_conversion(1, clip.id, group=True)
    pc.queue_conversion(1, clip.id)
    jobs = [pc.take_conversion(), pc.take_conversion()]
    assert {j["id"]: j["group"] for j in jobs} == {clip.id: False, clip.id + ".group": True}
    pc.finish_conversion(clip.id + ".group", PLAY + b" names", 700)
    assert pc.clip_state(1, clip.id)["state"] == "waiting", "the one with names is not the ordinary one"
    pc.finish_conversion(clip.id, PLAY, 700)
    said = pc.clip_state(1, clip.id, group=True)
    assert (said["state"], said["start"], said["moments"]) == ("ready", 700, [DROP])
    assert (root / "1" / f"{clip.id}.bundle.gz").read_bytes() == PLAY
    group = root / "1" / f"{clip.id}.group.bundle.gz"
    pc.prune(group.stat().st_mtime + 2 * 86400)
    assert not group.exists() and pc.clip_state(1, clip.id)["state"] == "ready"


def test_an_unreadable_clip_is_not_tried_twice(root, s):
    clip = s.get(PlayerClip, pc.store_clip(s, player(s, 1), raw(), custom=True))
    pc.request_conversion(s, clip)
    pc.take_conversion()
    pc.fail_conversion(clip.id, "the converter could not read it", retry=False)
    assert pc.request_conversion(s, clip)["state"] == "failed"
    assert not list((root / "queue").iterdir())


def test_a_machine_that_vanishes_loses_the_clip(root, s):
    clip = s.get(PlayerClip, pc.store_clip(s, player(s, 1), raw(), custom=True))
    pc.request_conversion(s, clip)
    now = (root / "queue" / clip.id).stat().st_mtime
    late = now + pc.CLAIM_SECONDS + 60
    assert pc.take_conversion(now) and pc.waiting_conversions(late) == 1
    assert pc.take_conversion(late)["id"] == clip.id
    os.utime(root / "claims" / clip.id, (now, now))
    assert pc.take_conversion(late) is None, "two machines tried"
    assert pc.clip_state(1, clip.id)["state"] == "failed"
    assert pc.request_conversion(s, clip)["state"] == "waiting", "not the clip's fault: try again"


def test_nobody_waits_forever(root, s):
    clip = s.get(PlayerClip, pc.store_clip(s, player(s, 1), raw(), custom=True))
    pc.request_conversion(s, clip)
    now = (root / "queue" / clip.id).stat().st_mtime
    pc.expire_conversions(now + pc.QUEUE_SECONDS - 5)
    assert pc.clip_state(1, clip.id)["state"] == "waiting"
    pc.expire_conversions(now + pc.QUEUE_SECONDS + 5)
    assert pc.clip_state(1, clip.id)["retry"] is True


def test_a_clip_deleted_while_it_waits_is_skipped(root, s):
    a, b = (s.get(PlayerClip, pc.store_clip(s, player(s, 1), raw(), custom=True)) for _ in range(2))
    pc.request_conversion(s, a)
    pc.request_conversion(s, b)
    (root / "1" / f"{a.id}.json.gz").unlink()
    assert pc.take_conversion()["id"] == b.id
    # Two clips queued at the same instant come out in either order.
    assert pc.take_conversion() is None
    pc.delete_files(1, b.id)
    with pytest.raises(pc.ClipError):
        pc.finish_conversion(b.id, PLAY, 0)
    assert not list((root / "queue").iterdir()) and not list((root / "claims").iterdir())


def test_one_user_cannot_fill_the_queue(root, s, monkeypatch):
    monkeypatch.setattr(pc, "MAX_WAITING_USER", 1)
    a, b = (s.get(PlayerClip, pc.store_clip(s, player(s, 1), raw(), custom=True)) for _ in range(2))
    other = s.get(PlayerClip, pc.store_clip(s, player(s, 2), raw(), custom=True))
    pc.request_conversion(s, a)
    with pytest.raises(pc.ClipError):
        pc.request_conversion(s, b)
    assert pc.request_conversion(s, other)["state"] == "waiting"


# -- routes ------------------------------------------------------------------ #
@pytest.fixture
def web(root, s, monkeypatch):
    import contextlib

    import web_api.routes.player_clips as routes

    @contextlib.contextmanager
    def session():
        yield s

    viewer = SimpleNamespace(id=0)
    monkeypatch.setattr(routes, "db_session", session)
    monkeypatch.setattr(routes, "current_user_id", lambda: viewer.id)
    monkeypatch.setattr(routes, "load_user", lambda s, user_id: None)
    import web_api

    return web_api.create_app().test_client(), viewer


async def test_the_owner_lists_opens_and_deletes(root, s, web):
    client, viewer = web
    clip_id = pc.store_clip(s, player(s, 1), raw([DROP]), custom=False)
    body = await (await client.get("/api/v1/me/players/1/clips")).get_json()
    assert [c["id"] for c in body["clips"]] == [clip_id]
    assert body["clips"][0]["moments"] == [{"type": "DROP", "name": "Drop: Eternal crystal"}]
    counts = await (await client.get("/api/v1/me/clips")).get_json()
    assert counts == {"players": [{"player_id": 1, "clips": 1}]}
    assert (await client.get(f"/api/v1/me/clips/{clip_id}/bundle")).status_code == 409
    assert (await (await client.post(f"/api/v1/me/clips/{clip_id}/open")).get_json())["state"] == "waiting"
    (root / "1" / f"{clip_id}.bundle.gz").write_bytes(b"\x1f\x8bplay")
    r = await client.get(f"/api/v1/me/clips/{clip_id}/bundle")
    assert await r.get_data() == b"\x1f\x8bplay"
    assert r.headers["Cache-Control"] == "private, no-store"

    viewer.id = 7
    assert await (await client.get("/api/v1/me/clips")).get_json() == {"players": []}
    for method, path in (("GET", ""), ("GET", "/bundle"), ("POST", "/open"), ("DELETE", "")):
        assert (await client.open(f"/api/v1/me/clips/{clip_id}{path}", method=method)).status_code == 404
    assert (await client.get("/api/v1/me/players/1/clips")).status_code == 404

    viewer.id = 0
    assert (await client.delete(f"/api/v1/me/clips/{clip_id}")).status_code == 200
    assert not list((root / "1").iterdir()) and not list((root / "queue").iterdir())


async def test_staff_may_watch_but_not_delete(root, s, web, monkeypatch):
    import web_api.routes.player_clips as routes
    from db.models import AuditLog, ClipMachineRun, ClipPost, ClipRender

    for model in (ClipRender, ClipPost, ClipMachineRun):
        model.__table__.create(s.get_bind())
    noted = []
    real_add = s.add
    monkeypatch.setattr(s, "add", lambda row: noted.append(row.target) if isinstance(row, AuditLog) else real_add(row))
    client, viewer = web
    clip_id = pc.store_clip(s, player(s, 1), raw([DROP]), custom=False)
    (root / "1" / f"{clip_id}.bundle.gz").write_bytes(b"\x1f\x8bplay")

    viewer.id = 7
    monkeypatch.setattr(routes, "load_user", lambda s, user_id: SimpleNamespace(is_superadmin=viewer.staff))
    viewer.staff = False
    for path in ("clips", "clips/overview"):
        assert (await client.get(f"/api/v1/admin/{path}")).status_code == 403
    assert (await client.get(f"/api/v1/me/clips/{clip_id}/bundle")).status_code == 404

    viewer.staff = True
    body = await (await client.get("/api/v1/admin/clips?player=min")).get_json()
    assert body["total"] == 1 and body["clips"][0]["player_name"] == "Mine"
    assert body["clips"][0]["state"] == "ready" and body["clips"][0]["videos"] == []
    assert (await (await client.get("/api/v1/admin/clips?player=%25")).get_json())["total"] == 0
    assert (await client.get(f"/api/v1/me/clips/{clip_id}")).status_code == 200
    assert not noted
    assert (await client.get(f"/api/v1/me/clips/{clip_id}/bundle")).status_code == 200
    assert noted == [f"clip:{clip_id} player:1"]
    assert (await client.delete(f"/api/v1/me/clips/{clip_id}")).status_code == 404
    assert (await client.post(f"/api/v1/me/clips/{clip_id}/video")).status_code == 404

    body = await (await client.get("/api/v1/admin/clips/overview")).get_json()
    assert body["clips"]["total"] == 1 and len(body["days"]) == 30
    assert body["disk"]["recordings"] > 0 and body["disk"]["playable"] == 6
    assert body["fly"] is None and body["videos"]["enabled"] is False


async def test_the_owner_asks_for_a_video(root, s, web, monkeypatch):
    from db.models import ClipRender

    ClipRender.__table__.create(s.get_bind())
    client, _viewer = web
    clip_id = pc.store_clip(s, player(s, 1), raw([DROP]), custom=False)
    url = f"/api/v1/me/clips/{clip_id}/video"
    assert (await (await client.get(url)).get_json())["state"] == "none"
    assert (await client.post(url)).status_code == 503  # Not set up.
    (root / "render.json").write_text('{"app": "a", "token": "t"}')
    assert (await (await client.post(url)).get_json())["state"] == "waiting"
    assert (await client.get(url + "/file")).status_code == 409
    s.query(ClipRender).one().status = "done"
    s.commit()
    (root / "1" / f"{clip_id}.mp4").write_bytes(b"video")
    r = await client.get(url + "/file")
    assert await r.get_data() == b"video" and r.headers["Content-Type"] == "video/mp4"


async def test_the_plugin_uploads_by_account(root, s, monkeypatch):
    import api.routes.player_clip as route

    monkeypatch.setattr(route, "get_db_session", lambda: s)
    app = Quart(__name__)
    app.register_blueprint(route.player_clip_bp)
    client = app.test_client()
    r = await client.post("/player/clip?acc_hash=111&player_name=Mine&custom=1", data=raw([DROP]))
    assert r.status_code == 201
    assert s.get(PlayerClip, (await r.get_json())["id"]).custom is True
    for query, status in (("", 422), ("?acc_hash=-1", 422), ("?acc_hash=999", 404), ("?acc_hash=333", 403)):
        r = await client.post(f"/player/clip{query}", data=raw())
        assert r.status_code == status
        assert (await r.get_json())["error"]
    assert (await client.post("/player/clip?acc_hash=111", data=b"junk")).status_code == 422


def test_erasure_takes_the_files(root, s, monkeypatch):
    from db import player_erasure as pe

    clip_id = pc.store_clip(s, player(s, 1), raw(), custom=True)
    left = pc.store_clip(s, player(s, 2), raw(), custom=True)
    plan = pe.Plan(player_id=1, user_id=None)
    assert pe.purge_files(plan, apply=False)["clip_dir"] == str(root / "1")
    assert (root / "1" / f"{clip_id}.json.gz").exists()
    pe.purge_files(plan, apply=True)
    assert not (root / "1").exists()
    pe.purge_files(pe.Plan(player_id=None, user_id=7, clip_files=[(2, left)]), apply=True)
    assert not list((root / "2").iterdir())
