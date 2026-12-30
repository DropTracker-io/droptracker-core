"""Clan audit log (GET /groups/{id}/audit).

What these pin: another clan's rows and staff-only actions never show, unchanged
saves are dropped while masked and case-only changes stay, credentials never
leave the API, and only full admins get in.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool
from werkzeug.exceptions import Forbidden

import web_api.routes.group_audit as mod

Base = declarative_base()
GID = 5


class AuditLog(Base):
    __tablename__ = "audit_log"
    id = sa.Column(sa.Integer, primary_key=True, autoincrement=True)
    actor_user_id = sa.Column(sa.Integer)
    group_id = sa.Column(sa.Integer)
    action = sa.Column(sa.String(64))
    target = sa.Column(sa.String(128))
    before = sa.Column(sa.Text)
    after = sa.Column(sa.Text)
    created_at = sa.Column(sa.DateTime)


class User(Base):
    __tablename__ = "users"
    user_id = sa.Column(sa.Integer, primary_key=True)
    discord_id = sa.Column(sa.String(35))
    username = sa.Column(sa.String(35))


class Player(Base):
    __tablename__ = "players"
    player_id = sa.Column(sa.Integer, primary_key=True)
    player_name = sa.Column(sa.String(35))


class GroupRole(Base):
    __tablename__ = "group_roles"
    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.String(35))


CFG = "group_configurations."
HOOK = "https://discord.com/api/webhooks/123/SECRETTOKEN"
ROWS = [
    # (group, actor, action, target, before, after)
    (GID, 0, "config.update", CFG + "minimum_value_to_notify", "1000", "2500000"),
    (GID, 7, "config.update", CFG + "notify_pets", "true", "true"),
    (GID, 7, "config.update", CFG + "clan_chat_name", "Clan", "clan"),
    (GID, 7, "config.update", CFG + "wom_verification_code", "***", "***"),
    (GID, 7, "config.update", CFG + "wom_verification_code", None, "111-222-333"),
    (GID, 7, "config.update", CFG + "lootboard_channel_id", HOOK, "123"),
    (GID, 7, "config.update.discord", CFG + "clan_log_channel_id", None, '"999"'),
    (GID, 0, "group.admin.add", "7", None, "user=7 discord=42"),
    (GID, 0, "group.role.grant", "796512360919334932", None, "role=Banker"),
    (GID, 0, "group.member.hide", "player:3", None, "plugin"),
    (GID, None, "group.bank.coffer", "group_bank_entries.1", None, "{}"),
    (GID, None, "player.reassign", "player:3", "user=1", "user=2"),
    (GID, 7, "data_removal.request", "data_removal:5", None, "x"),
    (GID, 7, "event.task.update", "web_event_tasks.1", "a", "b"),
    (6, 7, "config.update", CFG + "notify_pets", "true", "false"),
]


@pytest.fixture()
def env(monkeypatch):
    engine = sa.create_engine("sqlite://", poolclass=StaticPool,
                              connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory() as s:
        s.add_all([User(user_id=0, discord_id="1", username="Owner"),
                   User(user_id=7, discord_id="796512360919334932", username="Admin"),
                   Player(player_id=3, player_name="Zezima")])
        for i, (g, a, act, t, b, f) in enumerate(ROWS):
            s.add(AuditLog(group_id=g, actor_user_id=a, action=act, target=t, before=b,
                           after=f, created_at=datetime(2026, 1, 1) + timedelta(hours=i)))
        s.commit()

    @contextmanager
    def _db():
        with factory() as s:
            yield s

    import db.models as models

    state = SimpleNamespace(admin=True)

    def _assert_admin(*a, **k):
        if not state.admin:
            raise Forbidden()

    for name, value in {"db_session": _db, "AuditLog": AuditLog, "User": User, "Player": Player,
                        "current_user_id": lambda: 0, "load_user": lambda s, uid: None,
                        "manageable_guild_ids": lambda uid: set(),
                        "assert_group_admin": _assert_admin}.items():
        monkeypatch.setattr(mod, name, value)
    monkeypatch.setattr(models, "GroupRole", GroupRole, raising=False)
    return state


async def _get(query=""):
    import web_api

    client = web_api.create_app().test_client()
    return await client.get(f"/api/v1/groups/{GID}/audit{query}")


async def _body(query=""):
    resp = await _get(query)
    assert resp.status_code == 200, await resp.get_data(as_text=True)
    return await resp.get_json()


@pytest.mark.asyncio
async def test_only_this_clans_admin_actions(env):
    body = await _body()
    actions = [e["action"] for e in body["entries"]]
    assert actions == [
        "group.member.hide", "group.role.grant", "group.admin.add", "config.update.discord",
        "config.update", "config.update", "config.update", "config.update", "config.update",
    ]
    assert body["meta"]["total"] == 9
    assert [a["username"] for a in body["actors"]] == ["Admin", "Owner"]


@pytest.mark.asyncio
async def test_unchanged_dropped_case_change_and_masked_kept(env):
    settings = [e["setting"] for e in (await _body())["entries"]]
    assert "notify_pets" not in settings
    assert "clan_chat_name" in settings
    assert settings.count("wom_verification_code") == 2


@pytest.mark.asyncio
async def test_credentials_never_leave(env):
    text = await (await _get()).get_data(as_text=True)
    assert "SECRETTOKEN" not in text
    assert "111-222-333" not in text
    assert "discord=42" not in text


@pytest.mark.asyncio
async def test_values_subjects_and_user_zero(env):
    by = {(e["action"], e["setting"]): e for e in (await _body())["entries"]}
    assert by[("config.update.discord", "clan_log_channel_id")]["after"] == "999"
    assert by[("group.admin.add", None)]["subject"] == "Admin"
    assert by[("group.role.grant", None)]["subject"] == "Admin"
    assert by[("group.member.hide", None)]["subject"] == "Zezima"
    assert by[("config.update", "minimum_value_to_notify")]["actor"] == {
        "user_id": 0, "username": "Owner"}


@pytest.mark.asyncio
async def test_filters_and_paging(env):
    assert {e["category"] for e in (await _body("?category=access"))["entries"]} == {"access"}
    assert (await _body("?actor_user_id=0"))["meta"]["total"] == 4
    label = mod.get_config_field("minimum_value_to_notify")["label"]
    from urllib.parse import quote
    found = (await _body(f"?q={quote(label)}"))["entries"]
    assert [e["setting"] for e in found] == ["minimum_value_to_notify"]
    # Hidden values can't be probed through search.
    assert (await _body("?q=SECRETTOKEN"))["meta"]["total"] == 0
    page = await _body("?limit=4&page=3")
    assert len(page["entries"]) == 1 and page["meta"]["total"] == 9
    assert (await _get("?category=nope")).status_code == 422
    assert (await _get("?actor_user_id=x")).status_code == 422


@pytest.mark.asyncio
async def test_admins_only(env):
    env.admin = False
    assert (await _get()).status_code == 403
