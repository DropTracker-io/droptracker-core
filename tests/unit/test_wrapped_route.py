"""web_api/routes/wrapped.py: the preview gate and what a response carries.

Until a year is launched, a story must be invisible to everyone but staff and
the internal renderer, and it must say 404 rather than 403 so the preview does
not reveal who has one. The raw luck lines are batch-internal and must never be
served.
"""

import pytest

import web_api.routes.wrapped as route


class _Redis:
    def __init__(self, values=None):
        self.values = values or {}

    def get(self, key):
        return self.values.get(key)


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("WRAPPED_PUBLIC_YEARS", raising=False)


def test_not_public_by_default(monkeypatch):
    monkeypatch.setattr(route, "_redis", lambda: _Redis())
    assert route.wrapped_public(2026) is False


def test_public_via_env(monkeypatch):
    monkeypatch.setattr(route, "_redis", lambda: None)
    monkeypatch.setenv("WRAPPED_PUBLIC_YEARS", "2025, 2026")
    assert route.wrapped_public(2026) is True


def test_public_via_redis_switch(monkeypatch):
    monkeypatch.setattr(route, "_redis", lambda: _Redis({"wrapped:public:2026": b"1"}))
    assert route.wrapped_public(2026) is True
    assert route.wrapped_public(2027) is False


def test_redis_failure_keeps_it_private(monkeypatch):
    class _Broken:
        def get(self, key):
            raise RuntimeError("down")

    monkeypatch.setattr(route, "_redis", lambda: _Broken())
    assert route.wrapped_public(2026) is False


def test_render_token_or_staff_can_preview(monkeypatch):
    monkeypatch.setattr(route, "wrapped_public", lambda year: False)
    monkeypatch.setattr(route, "render_token_authorized", lambda: True)
    monkeypatch.setattr(route, "_viewer_is_staff", lambda: False)
    assert route._can_view(2026) is True

    monkeypatch.setattr(route, "render_token_authorized", lambda: False)
    assert route._can_view(2026) is False

    monkeypatch.setattr(route, "_viewer_is_staff", lambda: True)
    assert route._can_view(2026) is True


def test_luck_lines_are_never_served():
    payload = {"facts": {"luck": {}}, "slides": [], "luck_lines": [{"npc_id": 1}]}
    assert "luck_lines" not in route._public(payload)
    assert "facts" in route._public(payload)


def test_year_window():
    assert route._valid_year(2025) is False
    assert route._valid_year(2026) is True


def test_media_state_reads_the_story_first(monkeypatch):
    import importlib.util
    import os
    import sys

    path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                        "services", "wrapped_media.py")
    spec = importlib.util.spec_from_file_location("services.wrapped_media", path)
    wm = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "services.wrapped_media", wm)
    spec.loader.exec_module(wm)
    # services is a stub package in unit tests: `from services import x`
    # reads its attribute, not sys.modules.
    monkeypatch.setattr(sys.modules["services"], "wrapped_media", wm, raising=False)

    jobs = {
        "gif": {"status": "done", "url": "https://cdn/old.gif"},   # file no longer linked
        "video": {"status": "rendering"},
    }
    monkeypatch.setattr(wm, "status", lambda conn, year, pid: jobs)
    monkeypatch.setattr(route, "_redis", lambda: object())
    monkeypatch.setattr(route, "_read", lambda pid, year: {"media": {}})
    # A done job whose file the story no longer links is offered afresh.
    assert route._media_state(2026, 1) == {"video": {"status": "rendering"}}

    monkeypatch.setattr(route, "_read",
                        lambda pid, year: {"media": {"video": {"url": "https://cdn/v.mp4"}}})
    assert route._media_state(2026, 1) == {"video": {"status": "done", "url": "https://cdn/v.mp4"}}


def _status(exc):
    return getattr(exc, "status", None) or getattr(exc, "status_code", None)


def test_clan_story_is_gated_like_a_player_story(monkeypatch):
    import asyncio

    from web_api.common import ProblemException

    monkeypatch.setattr(route, "wrapped_public", lambda year: False)
    monkeypatch.setattr(route, "_can_view", lambda year: False)
    with pytest.raises(ProblemException) as exc:
        asyncio.run(route.get_group_wrapped(2026, 7))
    assert _status(exc.value) == 404


def test_clan_and_player_markers_never_collide(monkeypatch):
    import asyncio

    from web_api.common import ProblemException

    class _Store:
        def __init__(self):
            self.keys = {}

        def get(self, key):
            return self.keys.get(key)

        def set(self, key, value, nx=False, ex=None):
            if nx and key in self.keys:
                return False
            self.keys[key] = value
            return True

        def delete(self, key):
            self.keys.pop(key, None)

    store = _Store()
    monkeypatch.setattr(route, "wrapped_public", lambda year: True)
    monkeypatch.setattr(route, "_redis", lambda: store)

    async def run(kind):
        with pytest.raises(ProblemException):
            await route._serve(2026, 7, kind, lambda sid, y: None, lambda sid, y: None)

    asyncio.run(run("group"))
    assert "wrapped:nocard:2026:g7" in store.keys
    # A clan with no story must not hide player 7's.
    assert "wrapped:nocard:2026:7" not in store.keys
    asyncio.run(run("player"))
    assert "wrapped:nocard:2026:7" in store.keys


# --------------------------------------------------------------------------- #
# The clan designer
# --------------------------------------------------------------------------- #

def _plug(monkeypatch, name):
    import importlib.util
    import os
    import sys

    path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                        "services", f"{name}.py")
    spec = importlib.util.spec_from_file_location(f"services.{name}", path)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, f"services.{name}", mod)
    monkeypatch.setattr(sys.modules["services"], name, mod, raising=False)
    spec.loader.exec_module(mod)
    return mod


def test_designer_is_hidden_before_launch_even_from_clan_admins(monkeypatch):
    import asyncio

    from web_api.common import ProblemException

    admin_checked = []
    monkeypatch.setattr(route, "current_user_id", lambda: 5)
    monkeypatch.setattr(route, "_can_view", lambda year: False)
    monkeypatch.setattr(route, "wrapped_designer_open", lambda year: False)
    monkeypatch.setattr(route, "_assert_admin", lambda uid, gid: admin_checked.append(gid))
    with pytest.raises(ProblemException) as exc:
        asyncio.run(route._designer_gate(2026, 7))
    assert _status(exc.value) == 404 and admin_checked == []

    monkeypatch.setattr(route, "_can_view", lambda year: True)
    assert asyncio.run(route._designer_gate(2026, 7)) == 5
    assert admin_checked == [7]


def test_designer_opens_to_clan_admins_before_stories_go_public(monkeypatch):
    """wrapped:designer:{year} lets a clan's admins in while story pages stay
    staff-only; the admin check still runs."""
    import asyncio

    admin_checked = []
    monkeypatch.setattr(route, "current_user_id", lambda: 5)
    monkeypatch.setattr(route, "_can_view", lambda year: False)
    monkeypatch.setattr(route, "wrapped_designer_open", lambda year: True)
    monkeypatch.setattr(route, "_assert_admin", lambda uid, gid: admin_checked.append(gid))
    assert asyncio.run(route._designer_gate(2026, 7)) == 5
    assert admin_checked == [7]


def test_designer_switch_reads_env_and_redis(monkeypatch):
    class R:
        def __init__(self, v):
            self.v = v

        def get(self, k):
            return self.v if k == "wrapped:designer:2026" else None

    monkeypatch.setattr(route, "wrapped_public", lambda year: False)
    monkeypatch.delenv("WRAPPED_DESIGNER_YEARS", raising=False)
    monkeypatch.setattr(route, "_redis", lambda: R(None))
    assert route.wrapped_designer_open(2026) is False
    monkeypatch.setattr(route, "_redis", lambda: R(b"1"))
    assert route.wrapped_designer_open(2026) is True
    monkeypatch.setattr(route, "_redis", lambda: R(None))
    monkeypatch.setenv("WRAPPED_DESIGNER_YEARS", "2025, 2026")
    assert route.wrapped_designer_open(2026) is True


def test_served_clan_story_carries_its_design_and_track(monkeypatch):
    from contextlib import contextmanager

    music = _plug(monkeypatch, "wrapped_music")
    design = _plug(monkeypatch, "wrapped_design")

    @contextmanager
    def fake_session():
        yield object()

    monkeypatch.setattr(route, "db_session", fake_session)
    monkeypatch.setattr(music, "track_url", lambda slug: f"https://cdn/{slug}.m4a" if slug else None)

    monkeypatch.setattr(design, "load", lambda s, gid, year: {"music": "harmony", "order": ["pets"]})
    out = route._with_design({"slides": []}, 7, 2026)
    assert out["design"]["order"] == ["pets"]
    assert out["music"]["slug"] == "harmony" and out["music"]["url"] == "https://cdn/harmony.m4a"

    monkeypatch.setattr(design, "load", lambda s, gid, year: {"music": "none"})
    assert route._with_design({"slides": []}, 7, 2026)["music"] is None

    monkeypatch.setattr(design, "load", lambda s, gid, year: None)
    assert route._with_design({"slides": []}, 7, 2026)["music"]["slug"] == music.DEFAULT_TRACK
    assert route._with_design(None, 7, 2026) is None


# --------------------------------------------------------------------------- #
# Teaser: what a profile or clan page reads to link to a story
# --------------------------------------------------------------------------- #

def test_teaser_shape():
    payload = {"year": 2026, "subject": {"id": 7, "name": "Realists"},
               "facts": {"loot": {"total": 113_000_000_000}, "persona": {"title": "The Event Clan"}},
               "media": {"gif": {"url": "https://cdn/g.gif"}}, "luck_lines": [1]}
    assert route.teaser(payload) == {"exists": True, "year": 2026, "name": "Realists",
                                     "total_loot": 113_000_000_000, "persona": "The Event Clan",
                                     "gif_url": "https://cdn/g.gif"}
    assert route.teaser(None) == {"exists": False}
    assert route.teaser({"year": 2026})["persona"] is None


def _teaser(monkeypatch, *, public=True, staff=False, hidden=(), story=None, hidden_check=True):
    import asyncio
    import web_api
    import web_api.common as common

    monkeypatch.setattr(route, "wrapped_public", lambda year: public)
    monkeypatch.setattr(route, "_can_view", lambda year: public or staff)
    monkeypatch.setattr(common, "hidden_player_ids", lambda: set(hidden))
    reads = []

    def read(sid, year):
        reads.append(sid)
        return story

    async def go():
        async with web_api.create_app().app_context():
            resp = await route._serve_teaser(2026, 6959, read, hidden_check=hidden_check)
            return await resp.get_json(), resp.headers.get("Cache-Control", ""), reads

    return asyncio.run(go())


STORY = {"year": 2026, "subject": {"id": 6959, "name": "Zofad"}, "facts": {"loot": {"total": 5}}}


def test_teaser_reads_the_stored_story_and_never_builds_one(monkeypatch):
    body, cache, reads = _teaser(monkeypatch, story=STORY)
    assert body["exists"] is True and body["name"] == "Zofad" and reads == [6959]
    assert "private" not in cache
    body, _c, _r = _teaser(monkeypatch, story=None)
    assert body == {"exists": False}           # no story: nothing is generated


def test_teaser_hides_before_launch_and_for_hidden_players(monkeypatch):
    body, cache, reads = _teaser(monkeypatch, public=False, story=STORY)
    assert body == {"exists": False} and reads == [] and "no-store" in cache
    body, cache, _r = _teaser(monkeypatch, public=False, staff=True, story=STORY)
    assert body["exists"] is True and "no-store" in cache      # staff preview, never shared-cached
    body, _c, reads = _teaser(monkeypatch, hidden={6959}, story=STORY)
    assert body == {"exists": False} and reads == []
    body, _c, _r = _teaser(monkeypatch, hidden={6959}, story=STORY, hidden_check=False)
    assert body["exists"] is True                               # clans have no hidden list
