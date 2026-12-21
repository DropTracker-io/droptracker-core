"""POST /groups/<id>/embeds/<type>/test: the design editor's "Send test"
button (suggestion #292). The route only gates and queues; what lands in
Discord is the real sender's work (tests/unit/test_combined_notifications.py)."""

from __future__ import annotations

import importlib.util
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import web_api.routes.embeds as em

from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.ext.compiler import compiles


@compiles(LONGTEXT, "sqlite")
def _longtext_on_sqlite(_type, _compiler, **_kw):
    return "TEXT"


_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class _CM:
    def __enter__(self):
        return MagicMock()

    def __exit__(self, *exc):
        return False


class _Redis:
    def __init__(self):
        self.keys = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return False
        self.keys[key] = value
        return True

    def ttl(self, key):
        return 12

    def delete(self, key):
        self.keys.pop(key, None)


@pytest.fixture()
def wired(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "services.test_notifications", os.path.join(_REPO, "services/test_notifications.py"))
    tn = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tn)
    monkeypatch.setitem(sys.modules, "services.test_notifications", tn)
    calls = []
    outcome = {"result": {"ok": True, "combined": True, "player_name": "Rinev"}}

    def fake_queue(s, **kw):
        calls.append(kw)
        return outcome["result"]

    monkeypatch.setattr(tn, "queue_test", fake_queue)
    redis = _Redis()
    monkeypatch.setattr(em, "_rc", lambda: redis)
    monkeypatch.setattr(em, "current_user_id", lambda: 7)
    monkeypatch.setattr(em, "db_session", lambda: _CM())
    monkeypatch.setattr(em, "manageable_guild_ids", lambda uid: [])
    monkeypatch.setattr(em, "load_user", lambda s, uid: SimpleNamespace(id=uid, username="cammo"))
    perms = {"admin": True}

    def _assert(s, uid, gid, perm, guilds, user=None):
        assert perm == "settings.edit"
        if not perms["admin"]:
            em.abort_problem(403, "Forbidden")

    monkeypatch.setattr(em, "assert_group_permission", _assert)
    return SimpleNamespace(calls=calls, outcome=outcome, redis=redis, perms=perms)


@pytest.fixture()
def client():
    import web_api

    return web_api.create_app().test_client()


class TestSendTestEmbed:
    async def test_queues_one_test_as_the_admin(self, client, wired):
        r = await client.post("/api/v1/groups/42/embeds/clog/test")
        assert r.status_code == 200
        assert (await r.get_json())["combined"] is True
        assert wired.calls == [{"group_id": 42, "embed_type": "clog", "user_id": 7,
                                "requested_by": "cammo"}]

    async def test_cooldown_per_group(self, client, wired):
        assert (await client.post("/api/v1/groups/42/embeds/drop/test")).status_code == 200
        r = await client.post("/api/v1/groups/42/embeds/pet/test")
        assert r.status_code == 429
        assert len(wired.calls) == 1

    async def test_a_refusal_sets_no_cooldown(self, client, wired):
        wired.outcome["result"] = {"ok": False, "reason": "no_channel"}
        r = await client.post("/api/v1/groups/42/embeds/pet/test")
        assert r.status_code == 422
        assert wired.redis.keys == {}

    async def test_non_admins_are_refused(self, client, wired):
        wired.perms["admin"] = False
        assert (await client.post("/api/v1/groups/42/embeds/drop/test")).status_code == 403
        assert wired.calls == []

    @pytest.mark.parametrize("embed_type", ["lb", "pvp_kill"])
    async def test_types_without_a_sample(self, client, wired, embed_type):
        assert (await client.post(f"/api/v1/groups/42/embeds/{embed_type}/test")).status_code == 422

    async def test_not_on_the_defaults_group(self, client, wired):
        assert (await client.post("/api/v1/groups/1/embeds/drop/test")).status_code == 422


class TestQueueTestOnARealSchema:
    """queue_test against SQLite: the player pick, the channel gate, the row."""

    @pytest.fixture()
    def db(self, monkeypatch):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        from db.models import GroupConfiguration, NotificationQueue, NpcList, Player
        from db.models.associations import user_group_association

        spec = importlib.util.spec_from_file_location(
            "_tn_real", os.path.join(_REPO, "services/test_notifications.py"))
        tn = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tn)
        spec = importlib.util.spec_from_file_location(
            "services.combined_notifications", os.path.join(_REPO, "services/combined_notifications.py"))
        cn = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, "services.combined_notifications", cn)
        spec.loader.exec_module(cn)
        settings = {}
        monkeypatch.setattr(cn, "combine_enabled", lambda s, g, t: t in settings.get("combine", ()))

        import re

        from sqlalchemy import event

        engine = create_engine("sqlite://")

        @event.listens_for(engine, "connect")
        def _mysql_functions(dbapi_connection, _record):
            dbapi_connection.create_collation(
                "utf8mb4_general_ci", lambda a, b: (a.lower() > b.lower()) - (a.lower() < b.lower()))
            dbapi_connection.create_function(
                "REGEXP_REPLACE", 3, lambda s, pat, rep: re.sub(
                    pat.replace("[[:space:]]", r"\s"), rep, s) if s is not None else None,
                deterministic=True)

        for table in (Player.__table__, user_group_association, GroupConfiguration.__table__,
                      NotificationQueue.__table__, NpcList.__table__):
            table.create(engine)
        s = sessionmaker(bind=engine)()
        s.execute(Player.__table__.insert(), [
            {"player_id": 10, "player_name": "Alt", "user_id": 7},
            {"player_id": 11, "player_name": "Rinev", "user_id": 7}])
        s.add_all([NpcList(npc_id=8061, npc_name="Vorkath"),
                   GroupConfiguration(group_id=42, config_key="channel_id_to_post_loot",
                                      config_value="123")])
        s.execute(user_group_association.insert().values(player_id=11, group_id=42))
        s.commit()
        return SimpleNamespace(s=s, tn=tn, settings=settings, NQ=NotificationQueue)

    def test_uses_the_admins_account_in_this_clan(self, db):
        import json

        db.settings["combine"] = ("drop",)
        out = db.tn.queue_test(db.s, group_id=42, embed_type="drop", user_id=7, requested_by="cammo")
        assert out == {"ok": True, "combined": True, "player_name": "Rinev"}
        row = db.s.query(db.NQ).one()
        data = json.loads(row.data)
        assert (row.player_id, row.group_id, row.status) == (11, 42, "pending")
        assert data["test_source"] == "editor" and len(data["test_batch"]) == 3

    def test_pb_uses_a_real_npc(self, db):
        import json

        assert db.tn.queue_test(db.s, group_id=42, embed_type="pb", user_id=7, requested_by="")["ok"]
        assert json.loads(db.s.query(db.NQ).one().data)["npc_id"] == 8061

    def test_no_channel_and_no_account(self, db):
        assert db.tn.queue_test(db.s, group_id=42, embed_type="pet", user_id=7,
                                requested_by="")["reason"] == "no_channel"
        assert db.tn.queue_test(db.s, group_id=42, embed_type="drop", user_id=99,
                                requested_by="")["reason"] == "no_player"
        assert db.s.query(db.NQ).count() == 0
