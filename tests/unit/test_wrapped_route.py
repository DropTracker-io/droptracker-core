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
