"""``POST /v2/groups/{id}/members/confirm`` (ticket #620).

A clan site adds a player to its WiseOldMan group itself, then could not read
that player with its group key until our next roster sync. The key may now ask
about one player; the membership is written only if WiseOldMan lists them in
the clan's group. What must hold: only the clan's own group key may ask, a
member costs no WOM request, a "no" is not asked again straight away, and a
WOM outage is a 503, never a "not a member".
"""
from __future__ import annotations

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
    headers = {"X-RateLimit-Cost": "20"}


def _key(**overrides):
    key = {
        "key_id": 3, "label": "clan site", "tier": "standard", "scope": "group",
        "owner_type": "group", "owner_user_id": None, "group_id": GROUP,
        "limits": {"requests_per_min": 100, "cost_units_per_min": 10 ** 9,
                   "requests_per_day": 10 ** 6, "max_concurrency": 4},
    }
    key.update(overrides)
    return key


@pytest.fixture
def engine():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False},
                        poolclass=StaticPool)
    with eng.begin() as conn:
        for ddl in (
            "CREATE TABLE users (user_id INTEGER PRIMARY KEY, hidden INTEGER NULL)",
            "CREATE TABLE players (player_id INTEGER PRIMARY KEY, player_name VARCHAR(20), "
            "player_name_norm VARCHAR(20), user_id INTEGER NULL, hidden INTEGER NULL)",
            "CREATE TABLE user_group_association (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "player_id INTEGER NULL, user_id INTEGER NULL, group_id INTEGER NOT NULL)",
        ):
            conn.execute(text(ddl))
        for pid, name, hidden in ((1, "Eko", None), (2, "Newcomer", None), (3, "Ghost", 1)):
            conn.execute(text("INSERT INTO players (player_id, player_name, hidden) "
                              "VALUES (:p, :n, :h)"), {"p": pid, "n": name, "h": hidden})
        conn.execute(text("INSERT INTO user_group_association (player_id, group_id) "
                          "VALUES (1, 7)"))
    return eng


@pytest.fixture
def api(monkeypatch, engine):
    import data_api
    import data_api.auth as auth
    import data_api.usage as usage
    from data_api.routes import members as r
    from quart import g

    state = {"key": _key(), "forwarded": [], "redis": {}, "answer": (200, {"status": "added"})}

    async def _authenticate():
        g.api_key = state["key"]
        return None

    async def _forward(payload):
        state["forwarded"].append(payload)
        if isinstance(state["answer"], Exception):
            raise state["answer"]
        return state["answer"]

    class _Redis:
        def set(self, name, value, ex=None):
            state["redis"][name] = value
            return True

        def get(self, name):
            return state["redis"].get(name)

    def _visible(session, ids):
        # The real gate binds a tuple to ``IN :ids`` (PyMySQL expands it;
        # SQLite cannot), so apply the same rule one id at a time here.
        return [pid for pid in ids if session.execute(text(
            "SELECT 1 FROM players p LEFT JOIN users u ON u.user_id = p.user_id "
            "WHERE p.player_id = :pid AND COALESCE(p.hidden, 0) = 0 "
            "AND COALESCE(u.hidden, 0) = 0"), {"pid": pid}).first()]

    monkeypatch.setattr(r.scope, "visible_player_ids", _visible)
    monkeypatch.setattr(auth, "authenticate_request", _authenticate)
    monkeypatch.setattr(r, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(r, "check_and_charge", lambda *_a: _Decision())
    monkeypatch.setattr(usage, "record", lambda *a, **k: None)
    monkeypatch.setattr(usage, "touch_last_used", lambda *_a: False)
    monkeypatch.setattr(r, "_rate_ok", lambda _k: True)
    monkeypatch.setattr(r, "_redis", lambda: _Redis())
    monkeypatch.setattr(r, "_forward", _forward)
    return data_api.create_app().test_client(), state


AUTH = {"Authorization": "Bearer dtk_3_" + "a" * 32}


async def _post(client, body, group_id=GROUP):
    response = await client.post(f"/v2/groups/{group_id}/members/confirm",
                                 json=body, headers=AUTH)
    return response.status_code, await response.get_json()


@pytest.mark.asyncio
async def test_a_player_wom_lists_is_added(api):
    client, state = api
    status, body = await _post(client, {"player": "Newcomer"})
    assert status == 200
    assert body == {"group_id": 7, "player_id": 2, "player_name": "Newcomer",
                    "status": "added"}
    assert state["forwarded"] == [{"group_id": 7, "player_id": 2, "api_key_id": 3}]


@pytest.mark.asyncio
async def test_an_existing_member_costs_no_wom_request(api):
    client, state = api
    status, body = await _post(client, {"player": 1})
    assert status == 200 and body["status"] == "already_member"
    assert state["forwarded"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [
    {"group_id": OTHER},
    {"scope": "global", "owner_type": "global", "group_id": None},
    {"scope": "user", "owner_type": "user", "owner_user_id": 5, "group_id": None},
])
async def test_only_the_clans_own_group_key_may_ask(api, overrides):
    client, state = api
    state["key"] = _key(**overrides)
    status, body = await _post(client, {"player": "Newcomer"})
    assert status == 403 and body["error"] == "forbidden"
    assert state["forwarded"] == []


@pytest.mark.asyncio
async def test_the_global_pseudo_group_is_refused(api):
    client, state = api
    state["key"] = _key(group_id=2)
    status, _ = await _post(client, {"player": "Newcomer"}, group_id=2)
    assert status == 403 and state["forwarded"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, {"player": ""}, {"player": True},
                                  {"player": ["Newcomer"]}, {"player": "x" * 21}])
async def test_a_malformed_body_is_a_400(api, body):
    client, state = api
    status, payload = await _post(client, body)
    assert status == 400 and payload["error"] == "bad_request"
    assert state["forwarded"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("ref", ["Nobody", "Ghost", 999])
async def test_unknown_and_hidden_players_look_the_same(api, ref):
    client, state = api
    status, body = await _post(client, {"player": ref})
    assert status == 404 and body["error"] == "not_found"
    assert state["forwarded"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["not_in_wom_group", "opted_out", "no_wom_group"])
async def test_a_refusal_changes_nothing_and_is_not_asked_again_at_once(api, refusal):
    client, state = api
    state["answer"] = (200, {"status": refusal})
    status, body = await _post(client, {"player": "Newcomer"})
    assert status == 409 and body["error"] == refusal and body["player_id"] == 2
    status, body = await _post(client, {"player": "Newcomer"})
    assert status == 409 and body["error"] == refusal
    assert len(state["forwarded"]) == 1  # the second answer came from memory


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    (200, {"status": "wom_unavailable"}),
    (500, {}),
    (401, {"title": "Unauthorized"}),
    RuntimeError("connection refused"),
])
async def test_no_answer_is_a_503_and_is_retried_next_time(api, answer):
    client, state = api
    state["answer"] = answer
    status, body = await _post(client, {"player": "Newcomer"})
    assert status == 503 and body["error"] == "unavailable"
    state["answer"] = (200, {"status": "added"})
    status, body = await _post(client, {"player": "Newcomer"})
    assert status == 200 and body["status"] == "added"
    assert len(state["forwarded"]) == 2


@pytest.mark.asyncio
async def test_the_per_minute_ceiling(api, monkeypatch):
    from data_api.routes import members as r

    client, state = api
    monkeypatch.setattr(r, "_rate_ok", lambda _k: False)
    status, body = await _post(client, {"player": "Newcomer"})
    assert status == 429 and body["limit"] == "member_confirms_per_min"
    assert state["forwarded"] == []
