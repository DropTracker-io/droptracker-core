"""Screenshots and videos behind the plugin's recent submissions."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from api.routes import helpers
from api.routes.players import badge_icon_path

CDN = "https://video.droptracker.io/dt_img/user-upload/3/drop/Kree'arra/"


@pytest.mark.parametrize("stored, path", [
    (CDN + "Armadyl_hilt_(x).png", "user-upload/3/drop/Kree'arra/Armadyl_hilt_(x).png"),
    (CDN + "Armadyl%20hilt.png", "user-upload/3/drop/Kree'arra/Armadyl hilt.png"),
    ("https://www.droptracker.io/img/user-upload/3/a.png", None),
    ("https://elsewhere.example/dt_img/a.png", None),
    ("https://video.droptracker.io/clips/a.mp4", None),
    (None, None),
])
def test_only_our_cdn_becomes_a_screenshot_path(stored, path):
    assert helpers.screenshot_path(stored) == path


class _Query:
    def __init__(self, rows):
        self.rows = rows

    def join(self, *a):
        return self

    filter = join

    def all(self):
        if isinstance(self.rows, Exception):
            raise self.rows
        return self.rows


def _session(rows):
    return SimpleNamespace(query=lambda *a: _Query(rows))


def test_a_video_links_to_the_clans_own_post():
    posts = [SimpleNamespace(message_id="11", group_id=5), SimpleNamespace(message_id=None, group_id=5)]
    assert helpers.video_links(posts, _session([("11", "22", 33)])) == {"11": "33/22/11"}
    assert helpers.video_links(posts, _session([("11", "22", None)])) == {}
    assert helpers.video_links(posts[1:], None) == {}


def test_a_failed_video_lookup_costs_only_the_videos():
    posts = [SimpleNamespace(message_id="11", group_id=5)]
    assert helpers.video_links(posts, _session(RuntimeError("down"))) == {}


def test_badge_picture(monkeypatch):
    monkeypatch.setattr("os.path.exists", lambda p: p.endswith("/badges/emoji/1f6e1.png"))
    assert badge_icon_path(None, "\U0001f6e1\ufe0f") == "badges/emoji/1f6e1.png"
    assert badge_icon_path(None, "\U0001f451") is None
    assert badge_icon_path("https://www.droptracker.io/img/badges/x.png", "\U0001f451") == "badges/x.png"
    assert badge_icon_path(None, None) is None
