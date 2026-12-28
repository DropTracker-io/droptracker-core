"""POST /internal/groups/members/confirm -- the write behind the data API's
"confirm this member" call (ticket #620).

It sits on the public website API, so the shared secret is the only thing
between the internet and a clan's roster. With it, the membership is written
only when WiseOldMan lists the player in the clan's group; "WOM did not
answer" must never be read as either yes or no.
"""
from __future__ import annotations

import sys

import pytest

import web_api.routes.member_confirm as mc

SECRET = "s3cret-internal"
BODY = {"group_id": 7, "player_id": 2, "api_key_id": 3}
HEADERS = {"X-DT-Manual-Key": SECRET}


@pytest.fixture()
def client():
    import web_api

    return web_api.create_app().test_client()


@pytest.fixture()
def wired(monkeypatch):
    state = {"facts": {"status": "check", "player_id": 2, "player_name": "Newcomer",
                       "wom_group_id": 555},
             "listed": True, "asked": [], "joined": []}

    async def _listed(username, wom_group_id):
        state["asked"].append((username, wom_group_id))
        return state["listed"]

    def _join(group_id, player_id, api_key_id):
        state["joined"].append((group_id, player_id, api_key_id))
        return "added"

    monkeypatch.setenv("MANUAL_SUBMIT_KEY", SECRET)
    monkeypatch.setattr(mc, "_facts", lambda gid, pid: dict(state["facts"]))
    monkeypatch.setattr(mc, "_join", _join)
    monkeypatch.setattr(sys.modules["utils.wiseoldman"], "player_in_wom_group",
                        _listed, raising=False)
    return state


async def _post(client, headers, body=BODY):
    resp = await client.post("/api/v1/internal/groups/members/confirm",
                             json=body, headers=headers)
    return resp.status_code, await resp.get_json()


@pytest.mark.parametrize("headers", [{}, {"X-DT-Manual-Key": "wrong"}])
async def test_without_the_secret_nothing_happens(client, wired, headers):
    status, _ = await _post(client, headers)
    assert status == 401
    assert wired["asked"] == [] and wired["joined"] == []


async def test_an_unset_server_secret_refuses_everyone(client, wired, monkeypatch):
    monkeypatch.setenv("MANUAL_SUBMIT_KEY", "")
    status, _ = await _post(client, {"X-DT-Manual-Key": ""})
    assert status == 401 and wired["joined"] == []


async def test_a_player_wom_lists_is_joined(client, wired):
    status, body = await _post(client, HEADERS)
    assert status == 200
    assert body == {"status": "added", "player_id": 2, "player_name": "Newcomer"}
    assert wired["asked"] == [("Newcomer", 555)]
    assert wired["joined"] == [(7, 2, 3)]


@pytest.mark.parametrize("listed, expected", [(False, "not_in_wom_group"),
                                              (None, "wom_unavailable")])
async def test_no_and_no_answer_write_nothing(client, wired, listed, expected):
    wired["listed"] = listed
    status, body = await _post(client, HEADERS)
    assert status == 200 and body["status"] == expected
    assert wired["joined"] == []


@pytest.mark.parametrize("known", ["already_member", "opted_out", "no_wom_group",
                                   "untracked"])
async def test_what_we_already_know_never_reaches_wom(client, wired, known):
    wired["facts"] = {"status": known}
    status, body = await _post(client, HEADERS)
    assert status == 200 and body["status"] == known
    assert wired["asked"] == [] and wired["joined"] == []


async def test_missing_ids_are_a_400(client, wired):
    status, _ = await _post(client, HEADERS, {"group_id": 7})
    assert status == 400 and wired["joined"] == []
