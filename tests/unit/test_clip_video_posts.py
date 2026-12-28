"""Clip videos on Discord: noting a message, and adding the video to it."""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


def _load(name, path):
    """The real file: ``services`` is a stand-in in these tests."""
    spec = importlib.util.spec_from_file_location(name, Path(__file__).parents[2] / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


for _name in ("services.contribution_notifications", "services.event_notifications"):
    sys.modules.setdefault(_name, MagicMock())
posts = _load("_clip_video_posts_under_test", "services/clip_video_posts.py")
MP4 = b"\0\0\0\x18ftypisom" + b"x" * 50


class Refused(Exception):
    def __init__(self, status):
        super().__init__(status)
        self.status = status


class Http:
    def __init__(self, message, edit=None):
        self.message, self.edit, self.calls = message, edit, []

    async def get_message(self, channel, message_id):
        if isinstance(self.message, int):
            raise Refused(self.message)
        return self.message

    async def edit_message(self, payload, channel, message_id, files=None):
        self.calls.append(("edit", payload, [os.path.basename(f) for f in files], open(files[-1], "rb").read()))
        if self.edit:
            raise Refused(self.edit)
        return {"id": message_id}

    async def create_message(self, payload, channel, files=None):
        self.calls.append(("reply", payload, [os.path.basename(f) for f in files], open(files[0], "rb").read()))
        return {"id": "1"}


@pytest.fixture
def post(tmp_path):
    (tmp_path / "v.group.mp4").write_bytes(MP4)
    return {"id": 3, "channel_id": "10", "message_id": "20", "path": str(tmp_path / "v.group.mp4")}


async def test_the_screenshot_stays(post):
    http = Http({"attachments": [{"id": "77", "filename": "drop.png"}], "flags": 0})
    await posts.add_video(http, post)
    assert http.calls == [("edit", {"attachments": [{"id": "77"}, {"id": 0, "filename": "clip.mp4"}]},
                           ["clip.mp4"], MP4)]


EMBED = {"type": "rich", "title": "Eldritch orb", "color": 5, "content_scan_version": 4,
         "image": {"url": "https://cdn.discordapp.com/attachments/1/22/Eldritch_orb_a1.png?ex=6&hm=b",
                   "proxy_url": "https://media.discordapp.net/x", "width": 9, "height": 9},
         "thumbnail": {"url": "https://static.runelite.net/24517.png", "width": 1},
         "footer": {"text": "f", "proxy_icon_url": "p"}, "fields": []}


async def test_a_screenshot_inside_the_embed_is_sent_along(post, monkeypatch):
    asked = []
    monkeypatch.setattr(posts, "_fetch", lambda url: asked.append(url) or b"png")
    http = Http({"id": "20", "embeds": [EMBED], "attachments": []})
    await posts.add_video(http, post)
    (kind, payload, names, video), = http.calls
    assert asked == [EMBED["image"]["url"]] and kind == "edit" and video == MP4
    assert names == ["0_Eldritch_orb_a1.png", "clip.mp4"]
    assert payload == {
        "attachments": [{"id": 0, "filename": "0_Eldritch_orb_a1.png"}, {"id": 1, "filename": "clip.mp4"}],
        "embeds": [{"title": "Eldritch orb", "color": 5, "footer": {"text": "f"},
                    "image": {"url": "attachment://0_Eldritch_orb_a1.png"},
                    "thumbnail": {"url": "https://static.runelite.net/24517.png"}}]}


async def test_an_unreadable_screenshot_means_a_reply(post, monkeypatch):
    def gone(url):
        raise OSError("404")

    monkeypatch.setattr(posts, "_fetch", gone)
    http = Http({"id": "20", "embeds": [EMBED]})
    await posts.add_video(http, post)
    assert [c[0] for c in http.calls] == ["reply"]


@pytest.mark.parametrize("message, edit, kinds", [
    ({"flags": 1 << 15}, None, ["reply"]), ({"id": "20"}, 403, ["edit", "reply"]),
    ({"attachments": [{"id": "1", "filename": "clip.mp4"}]}, None, []),
])
async def test_a_reply_when_the_message_cannot_change(post, message, edit, kinds):
    http = Http(message, edit)
    await posts.add_video(http, post)
    assert [c[0] for c in http.calls] == kinds
    if "reply" in kinds:
        assert http.calls[-1][1]["allowed_mentions"] == {"parse": [], "replied_user": False}


async def test_trouble_is_tried_again_and_a_deleted_message_is_not(post):
    with pytest.raises(RuntimeError):
        await posts.add_video(Http({"id": "20"}, 503), post)
    with pytest.raises(LookupError):
        await posts.add_video(Http(404), post)


def test_guids_of_a_row():
    N = _load("_clip_notification_under_test", "services/notification_service.py")

    row = SimpleNamespace(data='{"guid": "a"}')
    assert N._guids_of(row, None) == ["a"]
    assert N._guids_of(row, SimpleNamespace(datas=[{"guid": "a"}, {}, {"guid": "b"}])) == ["a", "b"]
    assert N._guids_of(SimpleNamespace(data="junk"), None) == []


async def test_a_sent_notification_is_remembered(monkeypatch):
    ns = _load("_clip_notification_under_test", "services/notification_service.py")
    noted = []

    async def remember(channel, message, **about):
        noted.append((message.id, about))

    import services
    monkeypatch.setattr(services, "clip_video_posts", SimpleNamespace(remember=remember), raising=False)

    class Channel:
        id = 10
        relayed = False

        async def send(self, *args, **kwargs):
            return SimpleNamespace(id=2 ** 62)

    service = ns.NotificationService.__new__(ns.NotificationService)
    scope = ns._SendScope(1, group_id=5, notification_type="drop")
    scope._style = (False, True)
    scope.player_id, scope.guids = 1, ["guid-1"]
    token = ns._send_scope.set(scope)
    try:
        await service._send(Channel(), "hello")
        assert noted == [(2 ** 62, {"group_id": 5, "player_id": 1, "notification_type": "drop",
                                    "guids": ["guid-1"]})]
        Channel.relayed = True
        await service._send(Channel(), "hello")
        scope.guids, Channel.relayed = [], False
        await service._send(Channel(), "hello")
        assert len(noted) == 1
    finally:
        ns._send_scope.reset(token)
