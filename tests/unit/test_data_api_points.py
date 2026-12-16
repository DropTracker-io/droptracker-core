"""``/v2/groups/{id}/points``: the clan's board, and changes to it.

Suggestion #283: a clan syncing ranks on its own site needs the same all-time
totals the site's board shows, so the read must go through
``db/point_standings`` (current members only, manual adjustments included,
hidden players left out with their rank kept). The reads run for real against
SQLite.

Ticket #591: a clan bot may add or remove points, but only with a group key
staff minted for that, only for its own group, and a retried call carrying the
same ``external_id`` must not adjust twice.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

GROUP = 7
OTHER = 8


class _Decision:
    allowed = True
    reason = ""
    retry_after = None
    headers = {"X-RateLimit-Cost": "10"}


class _Slot:
    acquired = True

    def __init__(self, *_a):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def _key(**overrides):
    key = {
        "key_id": 3, "label": "clan bot", "tier": "standard", "scope": "group",
        "owner_type": "group", "owner_user_id": None, "group_id": GROUP,
        "limits": {"requests_per_min": 100, "cost_units_per_min": 10 ** 9,
                   "requests_per_day": 10 ** 6, "max_concurrency": 4},
        "can_submit": False, "submit_preapproved": False, "can_adjust_points": True,
    }
    key.update(overrides)
    return key


@pytest.fixture
def engine():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False},
                        poolclass=StaticPool)
    with eng.begin() as conn:
        for ddl in (
            "CREATE TABLE groups (group_id INTEGER PRIMARY KEY, group_name VARCHAR(40))",
            "CREATE TABLE users (user_id INTEGER PRIMARY KEY, hidden INTEGER NULL)",
            "CREATE TABLE players (player_id INTEGER PRIMARY KEY, player_name VARCHAR(20), "
            "player_name_norm VARCHAR(20), user_id INTEGER NULL, hidden INTEGER NULL)",
            "CREATE TABLE user_group_association (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "player_id INTEGER NULL, user_id INTEGER NULL, group_id INTEGER NOT NULL)",
            "CREATE TABLE player_points (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "player_id INTEGER NOT NULL, group_id INTEGER NULL, amount INTEGER NOT NULL, "
            "reason VARCHAR(125), date_added DATETIME)",
            "CREATE TABLE group_configurations (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "group_id INTEGER NOT NULL, config_key VARCHAR(60), config_value VARCHAR(255))",
            "CREATE TABLE group_point_seasons (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "group_id INTEGER NOT NULL, name VARCHAR(100), start_at DATETIME, end_at DATETIME)",
        ):
            conn.execute(text(ddl))
        conn.execute(text("INSERT INTO groups VALUES (7, 'Frontier'), (8, 'Other')"))
        for pid, name, hidden in ((1, "Eko", None), (2, "Koeppy", None),
                                  (3, "Ghost", 1), (4, "Leaver", None)):
            conn.execute(text("INSERT INTO players (player_id, player_name, hidden) "
                              "VALUES (:p, :n, :h)"), {"p": pid, "n": name, "h": hidden})
        for pid in (1, 2, 3):
            conn.execute(text("INSERT INTO user_group_association (player_id, group_id) "
                              "VALUES (:p, 7)"), {"p": pid})
        for pid, amount, when in ((1, 40, "2026-11-02 10:00:00"),
                                  (1, 25, "2026-12-03 10:00:00"),   # a manual adjustment
                                  (2, 90, "2026-12-05 10:00:00"),
                                  (3, 500, "2026-12-05 10:00:00"),  # hidden: rank 1, unnamed
                                  (4, 999, "2026-12-05 10:00:00")):  # left the clan
            conn.execute(text("INSERT INTO player_points (player_id, group_id, amount, "
                              "reason, date_added) VALUES (:p, 7, :a, 'x', :d)"),
                         {"p": pid, "a": amount, "d": when})
        conn.execute(text("INSERT INTO group_point_seasons (group_id, name, start_at, end_at) "
                          "VALUES (7, 'S1', '2026-11-01 00:00:00', '2026-12-01 00:00:00')"))
    return eng


@pytest.fixture
def api(monkeypatch, engine):
    import data_api
    import data_api.auth as auth
    import data_api.serving as serving
    import data_api.usage as usage
    from data_api.routes import points as r
    from quart import g

    factory = sessionmaker(bind=engine)
    state = {"key": _key(), "forwarded": [], "redis": {}}

    async def _authenticate():
        g.api_key = state["key"]
        return None

    async def _forward(payload):
        state["forwarded"].append(payload)
        return 200, {"entry_id": 900 + len(state["forwarded"]), "player_id": payload["player_id"],
                     "new_total": 65 + payload["amount"]}

    class _Redis:
        def set(self, name, value, nx=False, ex=None):
            if nx and name in state["redis"]:
                return False
            state["redis"][name] = value
            return True

        def get(self, name):
            return state["redis"].get(name)

        def delete(self, name):
            state["redis"].pop(name, None)

    monkeypatch.setattr(auth, "authenticate_request", _authenticate)
    for mod in (serving, r):
        monkeypatch.setattr(mod, "SessionLocal", factory)
        monkeypatch.setattr(mod, "check_and_charge", lambda *_a: _Decision())
        monkeypatch.setattr(mod, "Concurrency", _Slot)
    monkeypatch.setattr(usage, "record", lambda *a, **k: None)
    monkeypatch.setattr(usage, "touch_last_used", lambda *_a: False)
    monkeypatch.setattr(r, "_rate_ok", lambda _k: True)
    monkeypatch.setattr(r, "_redis", lambda: _Redis())
    monkeypatch.setattr(r, "_forward", _forward)
    monkeypatch.setattr("db.point_standings._active_cache", {})
    return data_api.create_app().test_client(), state


AUTH = {"Authorization": "Bearer dtk_3_" + "a" * 32}


async def _get(client, path):
    response = await client.get(path, headers=AUTH)
    return response.status_code, await response.get_json()


async def _post(client, body, group_id=GROUP):
    response = await client.post(f"/v2/groups/{group_id}/points/adjustments",
                                 json=body, headers=AUTH)
    return response.status_code, await response.get_json()


class TestBoard:
    @pytest.mark.asyncio
    async def test_all_time_matches_the_site_board(self, api):
        client, _ = api
        status, body = await _get(client, "/v2/groups/7/points")
        assert status == 200
        assert body["period"] == "all" and body["period_start"] is None
        # Ghost is hidden: counted for rank 1 but never named (a gap). Leaver
        # left the clan, so their 999 do not stand. Eko's adjustment counts.
        assert [(e["rank"], e["rsn"], e["points"]) for e in body["entries"]] == [
            (2, "Koeppy", 90), (3, "Eko", 65)]
        assert body["total"] == 2 and body["pages"] == 1
        assert body["entries"][1]["accounts"] == [{"player_id": 1, "rsn": "Eko", "points": 65}]

    @pytest.mark.asyncio
    async def test_month_and_season_windows(self, api):
        client, _ = api
        _, month = await _get(client, "/v2/groups/7/points?period=202612")
        assert [(e["rsn"], e["points"]) for e in month["entries"]] == [("Koeppy", 90), ("Eko", 25)]
        _, season = await _get(client, "/v2/groups/7/points?period=season:1")
        assert [(e["rsn"], e["points"]) for e in season["entries"]] == [("Eko", 40)]

    @pytest.mark.asyncio
    async def test_single_player_lookup(self, api):
        client, _ = api
        _, body = await _get(client, "/v2/groups/7/points?player=1")
        assert body["entry"]["points"] == 65 and body["entry"]["rank"] == 3
        _, body = await _get(client, "/v2/groups/7/points?player=Ghost")
        assert body["entry"] is None  # hidden players are never confirmed

    @pytest.mark.asyncio
    async def test_paging(self, api):
        client, _ = api
        _, body = await _get(client, "/v2/groups/7/points?limit=1&page=2")
        assert [e["rsn"] for e in body["entries"]] == ["Eko"]
        assert body["pages"] == 2 and body["page"] == 2

    @pytest.mark.asyncio
    async def test_bad_period_and_unknown_season(self, api):
        client, _ = api
        status, body = await _get(client, "/v2/groups/7/points?period=forever")
        assert status == 400 and body["error"] == "malformed_parameter"
        status, _ = await _get(client, "/v2/groups/7/points?period=season:99")
        assert status == 404

    @pytest.mark.asyncio
    async def test_another_groups_key_is_refused(self, api):
        client, state = api
        state["key"] = _key(group_id=OTHER)
        status, _ = await _get(client, "/v2/groups/7/points")
        assert status == 403

    @pytest.mark.asyncio
    async def test_global_key_respects_a_members_only_board(self, api, engine):
        client, state = api
        state["key"] = _key(scope="global", owner_type="global", group_id=None)
        status, _ = await _get(client, "/v2/groups/7/points")
        assert status == 200
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO group_configurations (group_id, config_key, "
                              "config_value) VALUES (7, 'points_leaderboard_public', '0')"))
        status, body = await _get(client, "/v2/groups/7/points")
        assert status == 403 and "members-only" in body["detail"]
        state["key"] = _key()  # the clan's own key still reads it
        status, _ = await _get(client, "/v2/groups/7/points")
        assert status == 200


class TestAdjustments:
    @pytest.mark.asyncio
    async def test_happy_path_forwards_and_reports_totals(self, api):
        client, state = api
        status, body = await _post(client, {"player": "Koeppy", "amount": 5,
                                            "reason": "Event attendance"})
        assert status == 201
        assert state["forwarded"] == [{"group_id": 7, "player_id": 2, "amount": 5,
                                       "reason": "Event attendance", "api_key_id": 3}]
        assert body["rsn"] == "Koeppy" and body["entry_id"] == 901
        assert body["duplicate"] is False
        # The forward is stubbed, so the board total is still the seeded 90.
        assert body["board_total"] == 90

    @pytest.mark.asyncio
    @pytest.mark.parametrize("overrides", [
        {"can_adjust_points": False},
        {"group_id": OTHER},
        {"scope": "global", "owner_type": "global", "group_id": None},
    ])
    async def test_keys_without_the_grant_are_refused(self, api, overrides):
        client, state = api
        state["key"] = _key(**overrides)
        status, body = await _post(client, {"player": "Koeppy", "amount": 5, "reason": "abc"})
        assert status == 403 and body["error"] == "forbidden"
        assert state["forwarded"] == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("body", [
        {"amount": 5, "reason": "abc"},
        {"player": "Koeppy", "amount": 0, "reason": "abc"},
        {"player": "Koeppy", "amount": 2.5, "reason": "abc"},
        {"player": "Koeppy", "amount": True, "reason": "abc"},
        {"player": "Koeppy", "amount": 10_000_000, "reason": "abc"},
        {"player": "Koeppy", "amount": 5, "reason": "x"},
        {"player": "Koeppy", "amount": 5},
    ])
    async def test_invalid_bodies_are_422(self, api, body):
        client, state = api
        status, out = await _post(client, body)
        assert status == 422 and out["error"] == "invalid_adjustment"
        assert state["forwarded"] == []

    @pytest.mark.asyncio
    async def test_non_member_is_404(self, api):
        client, state = api
        status, _ = await _post(client, {"player": "Leaver", "amount": 5, "reason": "abc"})
        assert status == 404 and state["forwarded"] == []

    @pytest.mark.asyncio
    async def test_player_id_zero_is_a_real_id(self, api):
        from data_api.routes.points import parse_adjustment

        assert parse_adjustment({"player_id": 0, "amount": 1, "reason": "abc"})["player"] == "0"

    @pytest.mark.asyncio
    async def test_retry_with_the_same_external_id_does_not_adjust_twice(self, api):
        client, state = api
        body = {"player": "Eko", "amount": -3, "reason": "Late", "external_id": "msg-77"}
        first_status, first = await _post(client, body)
        again_status, again = await _post(client, body)
        assert first_status == 201 and again_status == 200
        assert again["duplicate"] is True and again["entry_id"] == first["entry_id"]
        assert len(state["forwarded"]) == 1

    @pytest.mark.asyncio
    async def test_a_failed_write_releases_the_external_id(self, api, monkeypatch):
        from data_api.routes import points as r

        client, state = api

        async def _down(_payload):
            return 502, {}

        monkeypatch.setattr(r, "_forward", _down)
        body = {"player": "Eko", "amount": 3, "reason": "Late", "external_id": "msg-78"}
        status, _ = await _post(client, body)
        assert status == 503
        assert state["redis"] == {}

    @pytest.mark.asyncio
    async def test_write_side_refusal_is_422(self, api, monkeypatch):
        from data_api.routes import points as r

        client, _ = api

        async def _refuse(_payload):
            return 400, {"title": "Not a member", "detail": "Koeppy is not a member."}

        monkeypatch.setattr(r, "_forward", _refuse)
        status, body = await _post(client, {"player": "Koeppy", "amount": 3, "reason": "abc"})
        assert status == 422 and body["detail"] == "Koeppy is not a member."


class TestKeyDescriptor:
    def test_only_group_keys_carry_the_grant(self):
        from db.api_keys import key_descriptor

        row = SimpleNamespace(id=1, label="", tier_key="standard", scope="group",
                              owner_user_id=None, group_id=7, can_submit=False,
                              submit_preapproved=False, can_adjust_points=True)
        assert key_descriptor(row, None)["can_adjust_points"] is True
        row.scope, row.group_id, row.owner_user_id = "user", None, 5
        assert key_descriptor(row, None)["can_adjust_points"] is False

    def test_create_key_refuses_points_on_a_non_group_key(self):
        from db.api_keys import create_key

        with pytest.raises(ValueError):
            create_key(SimpleNamespace(), owner_user_id=5, can_adjust_points=True)
