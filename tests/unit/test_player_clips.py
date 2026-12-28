"""Recorder clips: what is accepted, who may open one, and what is cleaned up."""
from __future__ import annotations

import gzip
import importlib.util
import json
import os
import zlib
from datetime import datetime, timedelta
from pathlib import Path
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


def test_an_unclaimed_account_is_refused(root, s):
    with pytest.raises(pc.ClipError) as e:
        pc.store_clip(s, player(s, 3), raw([DROP]), custom=False)
    assert e.value.code == "unclaimed"
    assert s.query(PlayerClip).count() == 0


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


def load_converter(root):
    spec = importlib.util.spec_from_file_location(
        "convert_player_clips", Path(pc.__file__).parent.parent / "scripts" / "convert_player_clips.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.ROOT = root
    return module


def test_open_convert_play_and_forget(root, s, monkeypatch):
    conv = load_converter(root)
    clip = s.get(PlayerClip, pc.store_clip(s, player(s, 1), raw(), custom=True))
    assert pc.request_conversion(s, clip)["state"] == "waiting"
    assert pc.request_conversion(s, clip)["state"] == "waiting"
    assert [p.name for p in (root / "queue").iterdir()] == [clip.id]

    def away(*a):
        raise conv.Unreachable("the converter could not be reached")

    monkeypatch.setattr(conv, "convert", away)
    conv.main()
    assert not list((root / "queue").iterdir()), "the path unit must not spin"
    assert pc.clip_state(1, clip.id)["state"] == "failed"
    assert pc.request_conversion(s, clip)["state"] == "waiting", "not the clip's fault: try again"

    monkeypatch.setattr(conv, "convert", lambda clip_id, source: (1200, b"\x1f\x8bbundle"))
    conv.main()
    assert pc.request_conversion(s, clip) == {"state": "ready", "start": 1200, "error": None}

    bundle = root / "1" / f"{clip.id}.bundle.gz"
    conv.prune(bundle.stat().st_mtime + 6 * 86400)
    assert bundle.exists()
    conv.prune(bundle.stat().st_mtime + 8 * 86400)
    assert pc.clip_state(1, clip.id)["state"] == "stored", "the recording outlives it"
    assert (root / "1" / f"{clip.id}.json.gz").exists()


def test_an_unreadable_clip_is_not_tried_twice(root, s, monkeypatch):
    conv = load_converter(root)
    clip = s.get(PlayerClip, pc.store_clip(s, player(s, 1), raw(), custom=True))
    pc.request_conversion(s, clip)

    def broken(*a):
        raise ValueError("the converter could not read it")

    monkeypatch.setattr(conv, "convert", broken)
    conv.main()
    assert pc.request_conversion(s, clip)["state"] == "failed"
    assert not list((root / "queue").iterdir())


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
