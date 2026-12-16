"""POST /internal/points/adjust -- the write behind the data API's points
endpoint (ticket #591).

It sits on the public website API, so the shared secret is the only thing
between the internet and a clan's ledger: no secret, a wrong one, or an unset
one on the server must all be a 401 before anything is read. With the secret
it writes the same row the site's adjust form does, tagged ``[API]``.
"""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

import web_api.routes.points as pts

SECRET = "s3cret-internal"
BODY = {"group_id": 7, "player_id": 2, "amount": 5, "reason": "Event attendance",
        "api_key_id": 3}


@pytest.fixture()
def client():
    import web_api

    return web_api.create_app().test_client()


@pytest.fixture()
def wired(monkeypatch):
    calls = []

    @contextmanager
    def _cm():
        yield SimpleNamespace()

    def _apply(s, **kwargs):
        calls.append(kwargs)
        return {"entry_id": 11, "player_id": kwargs["player_id"],
                "player_name": "Koeppy", "amount": kwargs["amount"], "new_total": 95}

    monkeypatch.setenv("MANUAL_SUBMIT_KEY", SECRET)
    monkeypatch.setattr(pts, "db_session", _cm)
    monkeypatch.setattr(pts, "_assert_group_exists",
                        lambda s, gid: SimpleNamespace(group_id=gid, group_name="Frontier"))
    monkeypatch.setattr(pts, "_apply_adjustment", _apply)
    return calls


async def _post(client, headers, body=BODY):
    resp = await client.post("/api/v1/internal/points/adjust", json=body, headers=headers)
    return resp.status_code, await resp.get_json()


@pytest.mark.parametrize("headers", [{}, {"X-DT-Manual-Key": "wrong"}])
async def test_without_the_secret_nothing_is_written(client, wired, headers):
    status, _ = await _post(client, headers)
    assert status == 401
    assert wired == []


async def test_an_unset_server_secret_refuses_everyone(client, wired, monkeypatch):
    monkeypatch.setenv("MANUAL_SUBMIT_KEY", "")
    status, _ = await _post(client, {"X-DT-Manual-Key": ""})
    assert status == 401
    assert wired == []


async def test_with_the_secret_it_writes_an_api_tagged_row(client, wired):
    status, body = await _post(client, {"X-DT-Manual-Key": SECRET})
    assert status == 200 and body["entry_id"] == 11
    (call,) = wired
    assert call["reason_tag"] == "API" and call["actor"] is None
    assert call["amount"] == 5 and call["player_id"] == 2
    assert call["extra_details"] == {"api_key_id": 3}


async def test_zero_amount_is_refused(client, wired):
    status, _ = await _post(client, {"X-DT-Manual-Key": SECRET}, {**BODY, "amount": 0})
    assert status == 400
    assert wired == []
