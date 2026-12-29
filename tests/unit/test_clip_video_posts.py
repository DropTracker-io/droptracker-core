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


# --- where the video and the screenshot go ----------------------------------

V2 = 1 << 15
CDN = "https://cdn.discordapp.com/attachments/1/22/"


@pytest.fixture
def png(monkeypatch):
    monkeypatch.setattr(posts, "_fetch", lambda url: b"png")


def on_discord(payload, names, showing):
    """The message as Discord hands it back: shown files are links with an id,
    the rest is under ``attachments``."""
    ids = {n: str(900 + i) for i, n in enumerate(names)}

    def media(m):
        name = m["url"].removeprefix("attachment://")
        return {"url": CDN + name + "?ex=1&hm=2", "attachment_id": ids[name],
                "proxy_url": "p"} if name in ids else {"url": m["url"], "proxy_url": "p"}

    def part(p, n=[0]):
        n[0] += 1
        p = {**p, "id": n[0]}
        if "components" in p:
            p["components"] = [part(c) for c in p["components"]]
        if "accessory" in p:
            p["accessory"] = {**p["accessory"], "id": 99, "media": media(p["accessory"]["media"])}
        if "items" in p:
            p["items"] = [{"media": media(i["media"]), "spoiler": False} for i in p["items"]]
        return p

    return {"id": "20", "flags": V2, "components": [part(p) for p in payload["components"]],
            "attachments": [{"id": i, "filename": n, "url": CDN + n} for n, i in ids.items() if n not in showing]}


def shown(components):
    return [i["media"]["url"].removeprefix("attachment://") for c in posts.clip_card._walk(components)
            for i in c.get("items") or []]


async def _edit(post, message, layout):
    http = Http(message)
    await posts.add_video(http, {**post, "layout": layout, "locale": "en"})
    (kind, payload, names, video), = http.calls
    assert kind == "edit" and video == MP4
    return payload, names


async def test_video_inside_the_post(post, png):
    message = {"id": "20", "content": "<@5> got a drop", "embeds": [{**EMBED, "fields": [
        {"name": "Value:", "value": "1M", "inline": True}, {"name": "Party", "value": "a\nb"}]}]}
    payload, names = await _edit(post, message, "video_inside")
    assert names == ["screenshot.png", "clip.mp4"]
    assert payload["attachments"] == [{"id": 0, "filename": "screenshot.png"}, {"id": 1, "filename": "clip.mp4"}]
    assert (payload["flags"], payload["content"], payload["embeds"]) == (V2, None, [])
    assert payload["allowed_mentions"] == {"parse": []}
    text, above, card = payload["components"]
    assert text["content"] == "<@5> got a drop" and shown([above]) == ["screenshot.png"]
    assert card["accent_color"] == 5 and shown([card]) == ["clip.mp4"]
    section, facts, _, footer = card["components"]
    assert section["components"][0]["content"] == "### Eldritch orb"
    assert section["accessory"]["media"]["url"] == EMBED["thumbnail"]["url"]
    assert facts["content"] == "**Value:** 1M\n**Party**\na\nb" and footer["content"] == "-# f"


async def test_both_above_keeps_the_embed(post, png):
    payload, names = await _edit(post, {"id": "20", "embeds": [EMBED]}, "both_above")
    assert names == ["screenshot.png", "clip.mp4"] and "flags" not in payload
    assert payload["embeds"][0]["title"] == "Eldritch orb" and "image" not in payload["embeds"][0]


async def test_a_screenshot_above_the_post_can_move_inside_too(post, png):
    message = {"id": "20", "embeds": [{"title": "t"}],
               "attachments": [{"id": "7", "filename": "drop.JPG", "url": CDN + "drop.JPG"}]}
    payload, names = await _edit(post, message, "switch_button")
    assert names == ["screenshot.jpg", "clip.mp4"]
    assert [a["id"] for a in payload["attachments"]] == [0, 1]  # Not there twice.


@pytest.mark.parametrize("content, embeds", [("hi", [EMBED]), ("a line", [])])
async def test_the_button_swaps_back_and_forth(post, png, monkeypatch, content, embeds):
    monkeypatch.setitem(sys.modules, "interactions", SimpleNamespace(Extension=object, listen=lambda *_: lambda f: f))
    for name in ("interactions.api", "interactions.api.events"):
        monkeypatch.setitem(sys.modules, name, MagicMock())
    message = {"id": "20", "content": content, "embeds": embeds, "components": [
        {"type": 1, "id": 4, "components": [{"type": 2, "id": 5, "style": 5, "label": "Site", "url": "https://x"}]}]}
    if not embeds:
        message["attachments"] = [{"id": "7", "filename": "a.png", "url": CDN + "a.png"}]
    payload, names = await _edit(post, message, "switch_button")
    assert shown(payload["components"]) == ["clip.mp4"]
    button = _load("_clip_view_button_under_test", "services/clip_view_button.py")
    for now, label in (("screenshot.png", "Show video"), ("clip.mp4", "Show screenshot"), ("screenshot.png", "Show video")):
        live = on_discord(payload, names, shown(payload["components"]))
        reply = button.answer({"type": 3, "data": {"custom_id": "clip_view:en"}, "message": live})
        assert reply["type"] == 7
        payload = reply["data"]
        assert shown(payload["components"]) == [now]
        assert {a["id"] for a in payload["attachments"]} == {"900", "901"}  # Neither file is dropped.
        buttons = [c for c in posts.clip_card._walk(payload["components"]) if c["type"] == 2]
        assert [b["label"] for b in buttons] == [label, "Site"]
    live["attachments"], live["components"] = [], live["components"]
    gone = button.answer({"type": 3, "data": {"custom_id": "clip_view:en"}, "message": live})
    assert gone["type"] == 4 and gone["data"]["flags"] == 64
    assert button.answer({"type": 3, "data": {"custom_id": "clip_viewer"}, "message": live}) is None


@pytest.mark.parametrize("layout", ["video_inside", "both_above", "switch_button", "nonsense", None])
async def test_without_a_screenshot_the_video_goes_above(post, layout):
    payload, names = await _edit(post, {"id": "20", "embeds": [{"title": "t"}]}, layout)
    assert names == ["clip.mp4"] and "components" not in payload and "embeds" not in payload


async def test_a_long_post_or_a_refused_card_goes_above(post, png):
    long = {"id": "20", "embeds": [{**EMBED, "description": "x" * 4001}]}
    payload, _ = await _edit(post, long, "video_inside")
    assert "components" not in payload
    http = Http({"id": "20", "embeds": [EMBED]}, 400)
    await posts.add_video(http, {**post, "layout": "switch_button"})
    assert [(c[0], "components" in c[1]) for c in http.calls] == [("edit", True), ("edit", False), ("reply", False)]


async def test_a_card_that_has_its_video_is_left_alone(post, png):
    payload, names = await _edit(post, {"id": "20", "embeds": [EMBED]}, "video_inside")
    http = Http(on_discord(payload, names, shown(payload["components"])))
    await posts.add_video(http, post)
    assert http.calls == []


@pytest.mark.parametrize("layout", ["video_inside", "switch_button"])
async def test_staff_changes_reach_a_card(post, png, layout):
    card = posts.clip_card
    payload, names = await _edit(post, {"id": "20", "embeds": [EMBED]}, layout)
    media = shown(payload["components"])
    live = on_discord(payload, names, media)
    assert card.is_card(live) and card.note(live) is None
    live = on_discord(card.with_note(live, "Edited", "nl"), names, media)
    live = on_discord(card.with_note(live, "Again"), names, media)
    assert card.note(live) == "-# Edited\n-# Again"
    hidden = card.with_embed(live, {"title": "[HIDDEN]", "image": {"url": "https://x/shot.png"}})
    assert shown(hidden["components"]) == media and "Eldritch" not in str(hidden)
    assert ("clip_view" in str(hidden)) is (layout == "switch_button")
    assert {a["id"] for a in hidden["attachments"]} == {"900", "901"}


async def test_a_video_that_was_made_again_replaces_the_old_one(post, png):
    old = {"id": "8", "filename": "clip.mp4", "size": 5}
    http = Http({"id": "20", "embeds": [EMBED], "attachments": [old]})
    await posts.add_video(http, post)
    (kind, payload, names, video), = http.calls
    assert kind == "edit" and names == ["0_Eldritch_orb_a1.png", "clip.mp4"] and video == MP4
    assert [a["id"] for a in payload["attachments"]] == [0, 1]  # The old video is not kept.
    http = Http({"id": "20", "embeds": [EMBED], "attachments": [{**old, "size": len(MP4)}]})
    await posts.add_video(http, post)
    assert http.calls == []
