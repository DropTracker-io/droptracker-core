"""DELETE /me/players/<id>/pinned-model: undo the plugin's "Send Player Model".

Only the account's owner can, only the pin is cleared (the current outfit and
the stored files stay), and repeating it is harmless.
"""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from quart import Quart

import web_api.routes.me as routes
from web_api.common import ProblemException


class _Q:
    def __init__(self, row):
        self.row = row

    def filter(self, *a, **k):
        return self

    def first(self):
        return self.row


class _Session:
    """Scripted: each query() takes the next row, in order."""

    def __init__(self, *rows):
        self.rows, self.commits = list(rows), 0

    def query(self, *a, **k):
        assert self.rows, "unexpected query"
        return _Q(self.rows.pop(0))

    def commit(self):
        self.commits += 1


def _state(pinned):
    return SimpleNamespace(pinned_model_fingerprint=pinned, model_fingerprint="beef")


@pytest.fixture()
def call(monkeypatch):
    async def _call(*rows, user=SimpleNamespace(user_id=0)):
        session = _Session(*rows)

        @contextmanager
        def _db():
            yield session

        monkeypatch.setattr(routes, "db_session", _db)
        monkeypatch.setattr(routes, "current_user_id", lambda: 0)
        monkeypatch.setattr(routes, "load_user", lambda s, uid: user)
        app = Quart(__name__)
        app.register_error_handler(ProblemException, lambda e: e.to_response())
        app.register_blueprint(routes.me_bp)
        r = await app.test_client().delete("/me/players/3/pinned-model")
        return r, session
    return _call


async def test_clears_the_pin_and_keeps_the_current_outfit(call):
    state = _state("cafe")
    r, session = await call(SimpleNamespace(player_id=3), state)
    assert r.status_code == 200
    assert (await r.get_json()) == {"ok": True}
    assert state.pinned_model_fingerprint is None
    assert state.model_fingerprint == "beef"
    assert session.commits == 1


@pytest.mark.parametrize("state", [None, _state(None)])
async def test_nothing_pinned_is_fine_and_writes_nothing(call, state):
    r, session = await call(SimpleNamespace(player_id=3), state)
    assert r.status_code == 200
    assert session.commits == 0


async def test_someone_elses_account_is_a_404(call):
    # The state is never even looked up: no second row is scripted.
    r, session = await call(None)
    assert r.status_code == 404
    assert session.commits == 0


async def test_unknown_session_user_is_a_401(call):
    r, session = await call(user=None)
    assert r.status_code == 401
    assert session.commits == 0
