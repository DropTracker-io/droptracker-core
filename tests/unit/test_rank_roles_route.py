"""POST /groups/{id}/rank-roles/sync reads the ranks from WiseOldMan first.

Before (bug #330) it only asked the bot to reapply cached ranks, so a leader
who had just re-ranked the clan pressed "Sync now" and got the old ranks.
"""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

import web_api.routes.rank_roles as route


@pytest.fixture
def wired(monkeypatch):
    state = SimpleNamespace(age=3600, result=0, reads=0, modes=[])

    async def refresh(wom_id):
        state.reads += 1
        return state.result

    rr = SimpleNamespace(
        MANUAL_REFRESH_GAP_SECONDS=30,
        load_config_row=lambda s, gid: {"enabled": True},
        refresh_ranks=refresh,
        request_sync=lambda gid, mode: state.modes.append(mode) or True,
    )
    monkeypatch.setattr(route, "_rr", lambda: rr)
    monkeypatch.setattr(route, "current_user_id", lambda: 7)
    monkeypatch.setattr(route, "manageable_guild_ids", lambda uid: [])
    monkeypatch.setattr(route, "assert_group_permission", lambda *a, **k: None)
    monkeypatch.setattr(route, "db_session", lambda: nullcontext(None))
    monkeypatch.setattr(route, "_group_facts", lambda s, gid: (SimpleNamespace(wom_id=55), None, None))
    monkeypatch.setattr(route, "_ranks_age", lambda wom: state.age)
    monkeypatch.setattr(route, "_payload", lambda s, gid: {"group_id": gid})
    return state


async def _post():
    import web_api

    r = await web_api.create_app().test_client().post("/api/v1/groups/14/rank-roles/sync")
    assert r.status_code == 200
    return await r.get_json()


async def test_changed_ranks_are_shown_and_go_through_the_guard(wired):
    wired.result = 77
    body = await _post()
    assert body == {"ok": True, "refreshed": True, "ranks_changed": 77, "panel": {"group_id": 14}}
    assert wired.modes == ["full"]


async def test_unchanged_ranks_release_a_hold(wired):
    assert (await _post())["ranks_changed"] == 0
    assert wired.modes == ["force"]


async def test_second_press_reuses_the_ranks_just_read(wired):
    wired.age = 5
    assert (await _post())["refreshed"] is True
    assert wired.reads == 0 and wired.modes == ["force"]


async def test_wom_not_answering_is_reported(wired):
    wired.result = None
    assert (await _post())["refreshed"] is False
