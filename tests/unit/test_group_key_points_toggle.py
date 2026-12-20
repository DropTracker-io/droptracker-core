"""PATCH /groups/{id}/api-keys/{key} -- a group admin switches points access
(ticket #591) on or off for one of the group's own keys.

Owner's call 2026-12-17: unlike submit access, this is switchable on a live
key, by staff or by the group's own admins, because it only reaches that
group's points (which those admins can already change on the site).
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime

import pytest

import web_api.routes.api_keys as routes
from db.models import ApiKey


def _key(**overrides):
    row = ApiKey(id=41, token_hash="x", token_prefix="abcd1234", label="attendance bot",
                 scope="group", owner_user_id=None, group_id=457, tier_key="standard",
                 can_submit=False, submit_preapproved=False, can_adjust_points=False)
    for name, value in overrides.items():
        setattr(row, name, value)
    return row


class _Query:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, *_a, **_k):
        return self

    def first(self):
        return self.rows[0] if self.rows else None


@pytest.fixture()
def wired(monkeypatch):
    state = {"rows": [_key()], "audits": [], "admin": True, "commits": 0}

    class _Session:
        def query(self, *_a):
            return _Query(state["rows"])

        def commit(self):
            state["commits"] += 1

    @contextmanager
    def _cm():
        yield _Session()

    def _assert_admin(_s, _uid, gid):
        if not state["admin"]:
            from web_api.common import abort_problem

            abort_problem(403, "Forbidden", "Not an admin of this group.")

    import importlib

    # ``from db import api_keys`` can bind the models module under the test
    # stubs; the route needs the real helper module for _serialize.
    monkeypatch.setattr(routes, "keys", importlib.import_module("db.api_keys"))
    monkeypatch.setattr(routes, "db_session", _cm)
    monkeypatch.setattr(routes, "current_user_id", lambda: 5)
    monkeypatch.setattr(routes, "assert_group_admin", _assert_admin)
    monkeypatch.setattr(routes, "_audit", lambda *a, **k: state["audits"].append((a, k)))
    return state


@pytest.fixture()
def client():
    import web_api

    return web_api.create_app().test_client()


async def _patch(client, body, gid=457, kid=41):
    resp = await client.patch(f"/api/v1/groups/{gid}/api-keys/{kid}", json=body)
    return resp.status_code, await resp.get_json()


async def test_admin_switches_points_on_and_it_is_audited(client, wired):
    status, body = await _patch(client, {"can_adjust_points": True})
    assert status == 200 and body["can_adjust_points"] is True
    assert wired["rows"][0].can_adjust_points is True
    (args, kwargs), = wired["audits"]
    assert args[1] == "api_key.points_update" and '"by": "group_admin"' in kwargs["after"]


async def test_and_off_again(client, wired):
    wired["rows"][0].can_adjust_points = True
    status, body = await _patch(client, {"can_adjust_points": False})
    assert status == 200 and body["can_adjust_points"] is False


async def test_no_change_writes_no_audit_row(client, wired):
    await _patch(client, {"can_adjust_points": False})
    assert wired["audits"] == []


async def test_non_admin_is_refused(client, wired):
    wired["admin"] = False
    status, _ = await _patch(client, {"can_adjust_points": True})
    assert status == 403
    assert wired["rows"][0].can_adjust_points is False


async def test_another_groups_key_or_a_user_key_is_404(client, wired):
    wired["rows"] = []
    status, _ = await _patch(client, {"can_adjust_points": True})
    assert status == 404
    wired["rows"] = [_key(scope="user", group_id=None, owner_user_id=5)]
    status, _ = await _patch(client, {"can_adjust_points": True})
    assert status == 404


async def test_revoked_key_is_409(client, wired):
    wired["rows"] = [_key(revoked_at=datetime(2026, 12, 1))]
    status, _ = await _patch(client, {"can_adjust_points": True})
    assert status == 409


@pytest.mark.parametrize("body", [{}, {"can_adjust_points": "yes"}, {"label": "x"}])
async def test_only_the_points_switch_is_accepted(client, wired, body):
    status, _ = await _patch(client, body)
    assert status == 400
    assert wired["commits"] == 0
