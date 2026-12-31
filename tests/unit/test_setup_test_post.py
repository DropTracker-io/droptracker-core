"""POST/GET /groups/{id}/test-post: the setup wizard's last step."""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import web_api.routes.group_setup as gs

CHANNEL = "123456789012345678"


class _Col:
    """Stands in for a mapped column: any comparison is just accepted."""

    def __eq__(self, _o):
        return True

    def __ge__(self, _o):
        return True

    def desc(self):
        return self

    __hash__ = object.__hash__


class _Outbox:
    ref_type = ref_id = created_at = id = _Col()


class _Q:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, *a, **k):
        return self

    order_by = filter

    def all(self):
        return self.rows

    def first(self):
        return self.rows[0] if self.rows else None


def _row(**kw):
    base = dict(id=5, channel_id=CHANNEL, status="pending", created_at=datetime.now())
    return SimpleNamespace(**{**base, **kw})


@pytest.fixture
def wire(monkeypatch):
    import sys

    from web_api.common import abort_problem

    state = SimpleNamespace(rows=[], sent=[], channels={CHANNEL: {"name": "loot"}}, allowed=True)

    @contextmanager
    def _session():
        yield SimpleNamespace(query=lambda *a: _Q(state.rows))

    def _perm(*a, **k):
        if not state.allowed:
            abort_problem(403, "Forbidden", "no")

    def _enqueue(_s, **kw):
        state.sent.append(kw)
        return SimpleNamespace(id=77)

    monkeypatch.setattr(gs, "db_session", _session)
    monkeypatch.setattr(gs, "current_user_id", lambda: 1)
    monkeypatch.setattr(gs, "manageable_guild_ids", lambda _u: set())
    monkeypatch.setattr(gs, "assert_group_permission", _perm)
    monkeypatch.setattr(gs, "_load_group_or_404",
                        lambda _s, gid: SimpleNamespace(group_id=gid, group_name="Iron Lads", guild_id="1"))
    monkeypatch.setattr(gs, "_redis", lambda: None)
    monkeypatch.setattr(gs, "_channel_cache", lambda _c, _g: state.channels)
    real_own = gs._assert_own_channel

    def _own(s, group, channel_id):
        # Guild rows aren't modelled here; the group's own server is enough.
        s = SimpleNamespace(query=lambda *a: SimpleNamespace(filter=lambda *b: []))
        return real_own(s, group, channel_id)

    monkeypatch.setattr(gs, "_assert_own_channel", _own)
    monkeypatch.setattr(sys.modules["db.models"], "DiscordOutbox", _Outbox)
    monkeypatch.setitem(sys.modules, "services.discord_outbox", SimpleNamespace(enqueue=_enqueue))
    import utils.i18n

    monkeypatch.setattr(utils.i18n, "group_locale", lambda *_a: "en")
    return state


def _call(method, path, **kw):
    from quart import Quart

    from web_api.common import ProblemException

    app = Quart(__name__)
    app.register_blueprint(gs.group_setup_bp)

    @app.errorhandler(ProblemException)
    async def _problem(e):
        return {"detail": str(e)}, e.status

    async def go():
        res = await getattr(app.test_client(), method)(path, **kw)
        return res.status_code, await res.get_json()

    return asyncio.run(go())


def _post(channel=CHANNEL):
    return _call("post", "/groups/9/test-post", json={"channel_id": channel})


def test_queues_one_post_in_the_chosen_channel(wire):
    status, body = _post()
    assert (status, body["id"]) == (200, 77)
    (sent,) = wire.sent
    assert sent["channel_id"] == CHANNEL and sent["ref_id"] == 9
    assert "Iron Lads" in sent["embed"]["description"]


def test_refuses_a_channel_outside_the_clans_server(wire):
    assert _post("999999999999999999")[0] == 422
    assert wire.sent == []


def test_refuses_a_non_admin_and_a_missing_channel(wire):
    assert _post("")[0] == 422
    wire.allowed = False
    assert _post()[0] == 403
    assert wire.sent == []


def test_double_press_follows_the_post_already_queued(wire):
    wire.rows = [_row(id=41)]
    assert _post()[1]["id"] == 41
    assert wire.sent == []


def test_a_delivered_or_older_post_does_not_block_another(wire):
    wire.rows = [_row(status="sent"), _row(created_at=datetime.now() - timedelta(minutes=1))]
    assert _post()[1]["id"] == 77


def test_limited_per_group(wire):
    wire.rows = [_row(status="sent")] * gs.TEST_POST_LIMIT
    assert _post()[0] == 429
    assert wire.sent == []


@pytest.mark.parametrize("stored,shown", [
    ("pending", "pending"), ("sending", "pending"), ("sent", "sent"), ("failed", "failed")])
def test_status_hides_the_internal_claim_and_error(wire, stored, shown):
    wire.rows = [_row(status=stored, error="403 Missing Access")]
    status, body = _call("get", "/groups/9/test-post/5")
    assert status == 200 and body == {"id": 5, "status": shown}


def test_status_of_someone_elses_post_is_404(wire):
    assert _call("get", "/groups/9/test-post/5")[0] == 404
