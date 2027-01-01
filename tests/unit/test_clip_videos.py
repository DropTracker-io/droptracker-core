"""Clip videos: which message gets one, how the queue moves, and what is deleted."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta

import pytest
from quart import Quart

from db import clip_videos as cv
from db import player_clips as pc
from db.models import ClipMachineRun, ClipPost, ClipRender, PlayerClip
from tests.unit.test_player_clips import DROP, player, raw, root, s  # noqa: F401 (fixtures)

MP4 = b"\0\0\0\x18ftypisom" + b"x" * 50
NOW = datetime(2026, 12, 28, 12, 0, 0)


@pytest.fixture(autouse=True)
def setup(root, s, monkeypatch):  # noqa: F811
    engine = s.get_bind()
    for model in (ClipRender, ClipPost, ClipMachineRun):
        model.__table__.create(engine)
    root.mkdir(parents=True)
    (root / "render.json").write_text(json.dumps({
        "app": "render", "token": "FlyV1 t", "machines": ["m1", "m2"],
        "key_sha256": hashlib.sha256(b"key").hexdigest(), "hourly_usd": 0.2, "idle_usd_month": 0.4}))
    monkeypatch.setattr(cv, "utcnow", lambda: NOW)
    from utils import group_config
    monkeypatch.setattr(group_config, "get", lambda s, group_id, key, default=None:
                        "0" if group_id == 6 and key == cv.SETTING else None)
    monkeypatch.setattr(cv, "_next_wake", datetime.min)
    monkeypatch.setattr(cv, "_next_sync", datetime.min)
    monkeypatch.setattr(cv, "_next_prune", datetime.max)


def upload(s, player_id=1, moments=(DROP,)):  # noqa: F811
    return pc.store_clip(s, player(s, player_id), raw(list(moments)), custom=False, now=NOW)


def note(s, **over):  # noqa: F811
    post = ClipPost(**{"group_id": 5, "player_id": 1, "channel_id": "10", "message_id": "20",
                       "guids": '["guid-1"]', "status": "waiting", "tries": 0, "created_at": NOW, **over})
    s.add(post)
    s.commit()
    return post


def converted(root, clip_id, kind=".group", player_id=1, start=1500):  # noqa: F811
    (root / "queue" / (clip_id + kind)).unlink()
    (root / str(player_id) / f"{clip_id}{kind}.bundle.gz").write_bytes(b"\x1f\x8bplay")
    (root / str(player_id) / f"{clip_id}{kind}.json").write_text(
        json.dumps({"from": start, "moments": [DROP]}))


# -- which messages ---------------------------------------------------------- #
@pytest.mark.parametrize("change, kept", [
    ({}, True), ({"group_id": 6}, False), ({"group_id": 2}, False), ({"guild_id": 98}, False),
    ({"guild_id": None}, False), ({"guids": [None]}, False), ({"notification_type": "event_completed"}, False),
])
def test_only_the_clans_own_server_with_videos_on(s, monkeypatch, change, kept):  # noqa: F811
    from sqlalchemy import text
    s.execute(text("CREATE TABLE groups (group_id INTEGER, guild_id TEXT)"))
    s.execute(text("INSERT INTO groups VALUES (5, '99'), (6, '99'), (2, '99')"))
    s.commit()
    args = {"group_id": 5, "player_id": 1, "notification_type": "drop", "guids": ["guid-1"],
            "guild_id": 99, "channel_id": 10, "message_id": 20, **change}
    assert cv.record_post(s, **args) is kept
    assert s.query(ClipPost).count() == kept


@pytest.mark.parametrize("settings", [None, {"app": "render", "token": "t", "paused": True}])
def test_nothing_happens_until_it_is_switched_on(root, s, monkeypatch, settings):  # noqa: F811
    monkeypatch.setattr(cv, "_fly", lambda *a, **k: [])
    (root / "render.json").unlink()
    if settings:
        (root / "render.json").write_text(json.dumps(settings))
    note(s)
    assert cv.tick(s) == []
    with pytest.raises(pc.ClipError):
        cv.request_render(s, s.get(PlayerClip, upload(s)), names=False, reason="request")


# -- the whole way ----------------------------------------------------------- #
def test_from_message_to_video_and_gone_again(root, s, monkeypatch):  # noqa: F811
    calls = []
    monkeypatch.setattr(cv, "_fly", lambda cfg, path, post=False: calls.append((path, post)) or [])
    post = note(s)
    assert cv.tick(s) == [] and post.status == "waiting"

    clip_id = upload(s, moments=[["PB", "x", "other", 0], DROP])
    upload(s, 2)  # Someone else's clip with the same guid must not be taken.
    cv.tick(s)
    assert (post.status, post.clip_id) == ("matched", clip_id)
    assert (root / "queue" / f"{clip_id}.group").read_text() == "1"
    assert cv.claim(s, NOW) is None
    assert ("/m1/start", True) in calls and ("/m2/start", True) not in calls

    converted(root, clip_id)
    calls.clear()
    cv.tick(s)
    assert not calls, "the machine that prepared it asks for the video by itself"
    job = cv.claim(s, NOW)
    assert job == {"id": job["id"], "from": 1500, "name": "Mine", "moments": [DROP],
                   "max_bytes": cv.MAX_POST_BYTES}
    assert cv.claim(s, NOW) is None
    assert cv.job_bundle(s, int(job["id"])).endswith(f"{clip_id}.group.bundle.gz")

    with pytest.raises(pc.ClipError):
        cv.finish(s, int(job["id"]), b"not a video, not at all")
    with pytest.raises(pc.ClipError):
        cv.finish(s, int(job["id"]), MP4 + b"0" * cv.MAX_POST_BYTES)
    cv.finish(s, int(job["id"]), MP4, NOW + timedelta(seconds=12))
    assert cv.job_bundle(s, int(job["id"])) is None  # Readable only while worked on.
    render = s.query(ClipRender).one()
    assert (render.status, render.seconds, render.bytes) == ("done", 12, len(MP4))

    todo = cv.tick(s)
    assert [t["message_id"] for t in todo] == ["20"] and os.path.isfile(todo[0]["path"])
    cv.settle_post(s, todo[0]["id"])
    assert cv.tick(s) == [] and post.status == "sent"
    assert sorted(p.name for p in (root / "1").iterdir()) == [f"{clip_id}.json.gz"]


def test_a_message_without_a_clip_is_let_go(s, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cv, "_fly", lambda *a, **k: [])
    post = note(s, created_at=NOW - timedelta(minutes=31))
    cv.tick(s)
    assert post.status == "expired"


def test_a_new_message_does_not_wait_behind_others(s, monkeypatch):  # noqa: F811
    """With every clan on, hundreds of posts wait for clips that never come."""
    monkeypatch.setattr(cv, "_fly", lambda *a, **k: [])
    s.add_all([ClipPost(group_id=5, player_id=9, channel_id="1", message_id=str(i), guids='["x"]',
                        status="waiting", tries=0, created_at=NOW) for i in range(400)])
    s.commit()
    post, clip_id = note(s), upload(s)
    cv.tick(s)
    assert (post.status, post.clip_id) == ("matched", clip_id)


def test_a_deleted_clip_is_not_posted(root, s, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cv, "_fly", lambda *a, **k: [])
    post, clip_id = note(s), upload(s)
    cv.tick(s)
    converted(root, clip_id)
    cv.tick(s)
    job = cv.claim(s, NOW)
    cv.finish(s, int(job["id"]), MP4)
    s.delete(s.get(PlayerClip, clip_id))
    s.commit()
    pc.delete_files(1, clip_id)
    assert not list((root / "1").iterdir())
    assert cv.tick(s) == [] and post.status == "failed"


def test_turning_videos_off_stops_the_ones_under_way(root, s, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cv, "_fly", lambda *a, **k: [])
    post, clip_id = note(s), upload(s)
    cv.tick(s)
    converted(root, clip_id)
    cv.tick(s)
    cv.finish(s, int(cv.claim(s, NOW)["id"]), MP4)
    from utils import group_config
    monkeypatch.setattr(group_config, "get", lambda *a, **k: "0")
    assert cv.tick(s) == [] and post.status == "failed"


# -- failures ---------------------------------------------------------------- #
def ready_render(root, s):  # noqa: F811
    clip_id = upload(s)
    cv.request_render(s, s.get(PlayerClip, clip_id), names=False, reason="request")
    s.commit()
    converted(root, clip_id, kind="")
    cv.advance(s, NOW)
    return s.query(ClipRender).one()


def test_two_tries_and_a_silent_machine(root, s):  # noqa: F811
    render = ready_render(root, s)
    assert cv.claim(s, NOW)["max_bytes"] == cv.MAX_VIDEO_BYTES
    cv.job_failed(s, render.id, "no\nvideo")
    assert (render.status, render.error) == ("queued", "no video")
    cv.claim(s, NOW)
    cv.advance(s, NOW + timedelta(minutes=24))
    assert render.status == "rendering"
    cv.advance(s, NOW + timedelta(minutes=26))
    assert render.status == "failed" and render.tries == 2
    assert cv.render_state(render)["state"] == "failed"


def test_a_clip_the_converter_cannot_read_fails(root, s):  # noqa: F811
    clip_id = upload(s)
    cv.request_render(s, s.get(PlayerClip, clip_id), names=False, reason="request")
    s.commit()
    (root / "queue" / clip_id).unlink()
    said = root / "1" / f"{clip_id}.json"
    said.write_text('{"error": "the converter could not be reached", "retry": true}')
    cv.advance(s, NOW)
    render = s.query(ClipRender).one()
    assert render.status == "preparing"
    os.utime(said, (0, 0))
    cv.advance(s, NOW)
    assert (root / "queue" / clip_id).exists()
    (root / "queue" / clip_id).unlink()
    said.write_text('{"error": "the converter could not read it"}')
    cv.advance(s, NOW)
    assert render.status == "failed"


def test_limits(s, monkeypatch):  # noqa: F811
    ids = [upload(s) for _ in range(4)]
    for clip_id in ids[:3]:
        cv.request_render(s, s.get(PlayerClip, clip_id), names=False, reason="request")
    with pytest.raises(pc.ClipError) as refused:
        cv.request_render(s, s.get(PlayerClip, ids[3]), names=False, reason="request")
    assert refused.value.code == "busy"
    monkeypatch.setattr(cv, "MAX_DAY_PLAYER", 3)
    with pytest.raises(pc.ClipError) as refused:
        cv.request_render(s, s.get(PlayerClip, ids[3]), names=True, reason="post")
    assert refused.value.code == "video_limit"


# -- machines ---------------------------------------------------------------- #
def ev(kind, status, at):
    return {"type": kind, "status": status, "timestamp": int((at - datetime(1970, 1, 1)).total_seconds() * 1000)}


def test_machine_time_is_counted_once(root, s, monkeypatch):  # noqa: F811
    t = NOW - timedelta(hours=2)
    machine = {"id": "m1", "name": "render-1", "state": "started", "region": "iad",
               "config": {"guest": {"cpus": 4, "memory_mb": 8192}},
               "events": [ev("start", "started", t), ev("launch", "created", t - timedelta(hours=1))]}
    monkeypatch.setattr(cv, "_fly", lambda *a, **k: [machine])
    assert cv.sync_machines(s, cv.config(), NOW) is True
    machine["state"] = "stopped"
    machine["events"] = [ev("exit", "stopped", t + timedelta(minutes=30)), ev("start", "started", t)]
    assert cv.sync_machines(s, cv.config(), NOW) is False
    cv.sync_machines(s, cv.config(), NOW)
    run = s.query(ClipMachineRun).one()
    assert run.stopped_at - run.started_at == timedelta(minutes=30)
    report = cv.machine_report(s, NOW)
    assert report["months"][0] == {"month": "2026-12", "runs": 1, "seconds": 1800, "usd": 0.1}
    assert report["machines"][0]["name"] == "render-1"
    assert "token" not in json.dumps(report)


def test_a_stop_whose_start_fell_off_the_list(s, monkeypatch):  # noqa: F811
    t = NOW - timedelta(hours=1)
    s.add(ClipMachineRun(machine_id="m1", started_at=t))
    s.commit()
    machine = {"id": "m1", "state": "stopped", "events": [ev("exit", "stopped", t + timedelta(minutes=5))]}
    monkeypatch.setattr(cv, "_fly", lambda *a, **k: [machine])
    cv.sync_machines(s, cv.config(), NOW)
    assert s.query(ClipMachineRun).one().stopped_at == t + timedelta(minutes=5)


# -- the machines' door ------------------------------------------------------ #
async def test_only_the_machines_get_in(root, s, monkeypatch):  # noqa: F811
    import api.routes.clip_render as route

    monkeypatch.setattr(route, "get_db_session", lambda: s)
    app = Quart(__name__)
    app.register_blueprint(route.clip_render_bp)
    client = app.test_client()
    render = ready_render(root, s)
    render_id = render.id
    paths = [("GET", "/next"), ("GET", f"/{render_id}"), ("POST", f"/{render_id}"), ("POST", f"/{render_id}/failed")]
    for headers in ({}, {"Authorization": "Bearer no"}, {"Authorization": "Bearer "}):
        for method, path in paths:
            assert (await client.open("/clip-render" + path, method=method, headers=headers)).status_code == 404
    key = {"Authorization": "Bearer key"}
    assert (await client.get(f"/clip-render/{render_id}", headers=key)).status_code == 404  # Not claimed.
    assert (await (await client.get("/clip-render/next", headers=key)).get_json())["id"] == str(render_id)
    assert (await client.get("/clip-render/next", headers=key)).status_code == 204
    r = await client.get(f"/clip-render/{render_id}", headers=key)
    assert await r.get_data() == b"\x1f\x8bplay"
    assert (await client.post(f"/clip-render/{render_id}", headers=key, data=b"junk")).status_code == 422
    assert (await client.post(f"/clip-render/{render_id}", headers=key, data=MP4)).status_code == 200
    assert (await client.post(f"/clip-render/{render_id}", headers=key, data=MP4)).status_code == 404


async def test_a_machine_makes_a_clip_playable(root, s, monkeypatch):  # noqa: F811
    import api.routes.clip_render as route

    monkeypatch.setattr(route, "get_db_session", lambda: s)
    app = Quart(__name__)
    app.register_blueprint(route.clip_render_bp)
    client, key = app.test_client(), {"Authorization": "Bearer key"}
    render = ready_render(root, s)
    clip_id = upload(s)
    pc.queue_conversion(1, clip_id)
    path = f"/clip-render/prepare/{clip_id}"
    for method, at in (("GET", path), ("POST", path), ("POST", path + "/failed")):
        assert (await client.open(at, method=method)).status_code == 404  # No key.
        assert (await client.open(at, method=method, headers=key)).status_code == 404  # Not claimed.

    # Someone may be waiting to watch it, so it goes before the video.
    job = await (await client.get("/clip-render/next?prepare=1", headers=key)).get_json()
    assert job == {"kind": "prepare", "id": clip_id, "group": False, "max_bytes": pc.MAX_BUNDLE_BYTES}
    assert (await (await client.get("/clip-render/next?prepare=1", headers=key)).get_json())["id"] == str(render.id)
    got = await (await client.get(path, headers=key)).get_data()
    assert got == (root / "1" / f"{clip_id}.json.gz").read_bytes()
    assert (await client.post(path + "?from=900", headers=key, data=b"junk")).status_code == 422
    assert (await client.post(path + "?from=900", headers=key, data=b"\x1f\x8bplay")).status_code == 200
    assert pc.clip_state(1, clip_id)["start"] == 900

    other = upload(s)
    pc.queue_conversion(1, other)
    assert (await client.get("/clip-render/next", headers=key)).status_code == 204  # An older worker.
    await client.get("/clip-render/next?prepare=1", headers=key)
    r = await client.post(f"/clip-render/prepare/{other}/failed", headers=key, data=b"no\nroom")
    assert r.status_code == 200
    assert (pc.clip_state(1, other)["error"], pc.clip_state(1, other)["retry"]) == ("no room", False)


def test_an_opened_clip_starts_a_machine(root, s, monkeypatch):  # noqa: F811
    calls = []
    monkeypatch.setattr(cv, "_fly", lambda cfg, path, post=False: calls.append(path) or [])
    clip_id = upload(s)
    cv.tick(s)
    assert "/m1/start" not in calls
    (root / "render.json").write_text(json.dumps({**cv.config(), "paused": True}))
    pc.queue_conversion(1, clip_id)
    cv.tick(s)
    assert "/m1/start" in calls, "opened clips work while videos are paused"


# -- the button to the website's viewer -------------------------------------- #
@pytest.mark.parametrize("stored, there", [(None, True), ("1", True), ("0", False), ("false", False)])
def test_a_clan_can_turn_the_viewer_button_off(s, monkeypatch, tmp_path, stored, there):  # noqa: F811
    from utils import group_config

    clip = upload(s)
    note(s, clip_id=clip, status="matched")
    s.add(ClipRender(clip_id=clip, player_id=1, names=True, reason="post", status="done", created_at=NOW))
    s.commit()
    video = tmp_path / "v.mp4"
    video.write_bytes(MP4)
    monkeypatch.setattr(cv, "video_path", lambda render: str(video))
    monkeypatch.setattr(group_config, "get", lambda s, group_id, key, default=None:
                        stored if key == cv.VIEWER_SETTING else None)
    (post,) = cv.deliverable(s, NOW)
    assert post["path"] == str(video)
    assert (post["viewer"] is not None) is there
    if there:
        assert f"/clips/shared/{clip}/" in post["viewer"]
