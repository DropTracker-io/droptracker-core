"""Roster routes keep roles and the legacy grants in step (web172a, phase 1).

Drives the real admin / event-manager / ownership routes over SQLite with the
real models, then asks scripts.group_roles_sync whether the two stores agree.
Phase 1 must not change who can do what, so after every flow the drift report
has to be empty.
"""
from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import web_api.deps as deps
import web_api.routes.group_admin as ga
from db import group_roles as gr
from db.models import (
    AuditLog,
    GroupAdmin,
    GroupConfiguration,
    GroupEventManager,
    GroupRole,
    GroupRoleMember,
    User,
)
from scripts import group_roles_sync as sync

from sqlalchemy.dialects.mysql import LONGTEXT, TINYINT
from sqlalchemy.ext.compiler import compiles


@compiles(TINYINT, "sqlite")
def _tinyint_on_sqlite(type_, compiler, **kw):  # users.public is a MySQL TINYINT
    return "INTEGER"


@compiles(LONGTEXT, "sqlite")
def _longtext_on_sqlite(type_, compiler, **kw):  # group_configurations.long_value
    return "TEXT"


GID = 5
# user_id 0 is a real account; the owner being 0 keeps truthiness bugs honest.
OWNER, ALICE, BOB = 0, 7, 8
DID = {OWNER: "100000000000000000", ALICE: "200000000000000000", BOB: "300000000000000000"}
STRANGER_DID = "900000000000000000"


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setenv("JWT_TOKEN_KEY", "jwt-secret-for-tests")
    engine = sa.create_engine("sqlite://", poolclass=StaticPool,
                              connect_args={"check_same_thread": False})
    tables = [t.__table__ for t in (User, GroupAdmin, GroupEventManager, GroupConfiguration,
                                    AuditLog, GroupRole, GroupRoleMember)]
    User.metadata.create_all(engine, tables=tables)
    factory = sessionmaker(bind=engine)
    with factory() as s:
        for uid, name in ((OWNER, "owner"), (ALICE, "alice"), (BOB, "bob")):
            s.execute(sa.insert(User.__table__).values(
                user_id=uid, discord_id=DID[uid], username=name, auth_token="x"))
        s.add(GroupAdmin(group_id=GID, user_id=OWNER, role="owner"))
        s.commit()

    @contextmanager
    def _db_session():
        s = factory()
        try:
            yield s
        finally:
            s.close()

    state = SimpleNamespace(factory=factory, user=OWNER)
    monkeypatch.setattr(ga, "db_session", _db_session)
    monkeypatch.setattr(ga, "current_user_id", lambda: state.user)
    load = lambda s, uid: SimpleNamespace(user_id=uid, is_superadmin=False)  # noqa: E731
    monkeypatch.setattr(ga, "load_user", load)
    monkeypatch.setattr(deps, "load_user", load)
    monkeypatch.setattr(ga, "assert_group_admin", lambda *a, **k: "admin")
    monkeypatch.setattr(ga, "manageable_guild_ids", lambda uid: set())
    monkeypatch.setattr(ga, "discord_perms_grant_admin", lambda s, gid: True)
    monkeypatch.setattr(ga, "_notify_group", lambda s, gid, content: None)
    monkeypatch.setattr(ga, "_code_status", lambda s, gid, uid: {})
    monkeypatch.setattr(sys.modules["db"], "group_verification_codes",
                        SimpleNamespace(clear_code=lambda *a: False), raising=False)
    return state


@pytest.fixture()
def client():
    import web_api

    return web_api.create_app().test_client()


def _drift(env):
    """Run the sync script's comparison against the SQLite state."""
    with env.factory() as s:
        owner = s.query(GroupAdmin.user_id).filter_by(group_id=GID, role="owner").scalar()
        admins = s.query(GroupAdmin.user_id, User.discord_id).join(
            User, User.user_id == GroupAdmin.user_id).filter(GroupAdmin.group_id == GID).all()
        managers = [u for (u,) in s.query(GroupEventManager.user_id).filter_by(group_id=GID)]
        row = s.query(GroupConfiguration).filter_by(group_id=GID, config_key="authed_users").first()
        authed = json.loads(row.config_value or row.long_value) if row else []
        legacy = sync.legacy_view(owner, [a for a, _ in admins], managers, authed,
                                  [d for _, d in admins if d])
        roles = sync.RoleView()
        for key, uid, did in (s.query(GroupRole.system_key, GroupRoleMember.user_id,
                                      GroupRoleMember.discord_id)
                              .join(GroupRoleMember, GroupRoleMember.role_id == GroupRole.id)
                              .filter(GroupRoleMember.group_id == GID)):
            if key == "admin":
                (roles.admins.add(uid) if uid is not None else roles.pending.add(did))
            elif key == "event_manager" and uid is not None:
                roles.managers.add(uid)
        return sync.drift(legacy, roles)


def _held(env, uid=None, did=None):
    with env.factory() as s:
        q = (s.query(GroupRole.system_key)
             .join(GroupRoleMember, GroupRoleMember.role_id == GroupRole.id)
             .filter(GroupRoleMember.group_id == GID))
        if uid is not None:
            q = q.filter(GroupRoleMember.user_id == uid)
        if did is not None:
            q = q.filter(GroupRoleMember.discord_id == did)
        return sorted(k for (k,) in q)


async def _post(client, path, body):
    return await client.post(f"/api/v1/groups/{GID}/{path}", json=body)


async def _delete(client, path, body):
    return await client.delete(f"/api/v1/groups/{GID}/{path}", json=body)


@pytest.mark.asyncio
async def test_add_and_remove_admin(env, client):
    assert (await _post(client, "authorized-users", {"identifier": "alice"})).status_code == 200
    assert _held(env, ALICE) == ["admin"]
    assert _drift(env) == []
    assert (await _delete(client, "authorized-users", {"user_id": ALICE})).status_code == 200
    assert _held(env, ALICE) == []
    assert _drift(env) == []


@pytest.mark.asyncio
async def test_admin_added_by_discord_id_is_pending(env, client):
    resp = await _post(client, "authorized-users", {"identifier": STRANGER_DID})
    assert resp.status_code == 200
    assert _held(env, did=STRANGER_DID) == ["admin"]
    assert _drift(env) == []
    assert (await _delete(client, "authorized-users",
                          {"discord_id": STRANGER_DID})).status_code == 200
    assert _held(env, did=STRANGER_DID) == []
    assert _drift(env) == []


@pytest.mark.asyncio
async def test_event_manager_then_admin_then_removed(env, client):
    assert (await _post(client, "event-managers", {"identifier": "bob"})).status_code == 200
    assert _held(env, BOB) == ["event_manager"]
    assert _drift(env) == []
    # Promoting to admin retires the manager grant in both stores...
    assert (await _post(client, "authorized-users", {"identifier": "bob"})).status_code == 200
    assert _held(env, BOB) == ["admin"]
    assert _drift(env) == []
    # ...so removing the admin leaves nothing behind on either side.
    assert (await _delete(client, "authorized-users", {"user_id": BOB})).status_code == 200
    assert _held(env, BOB) == []
    with env.factory() as s:
        assert s.query(GroupEventManager).count() == 0
    assert _drift(env) == []


@pytest.mark.asyncio
async def test_remove_event_manager(env, client):
    await _post(client, "event-managers", {"identifier": "bob"})
    assert (await _delete(client, "event-managers", {"user_id": BOB})).status_code == 200
    assert _held(env, BOB) == []
    assert _drift(env) == []


@pytest.mark.asyncio
async def test_transfer_ownership(env, client):
    await _post(client, "authorized-users", {"identifier": "alice"})
    resp = await _post(client, "ownership/transfer", {"user_id": ALICE})
    assert resp.status_code == 200, await resp.get_data()
    assert _held(env, ALICE) == []          # the new owner holds no roles
    assert _held(env, OWNER) == ["admin"]   # the old owner is now an admin
    assert _drift(env) == []


@pytest.mark.asyncio
async def test_claim_ownership(env, client):
    await _post(client, "authorized-users", {"identifier": "alice"})
    with env.factory() as s:
        s.query(GroupAdmin).filter_by(group_id=GID, role="owner").delete()
        s.commit()
    env.user = ALICE
    resp = await _post(client, "ownership/claim", {})
    assert resp.status_code == 200, await resp.get_data()
    assert _held(env, ALICE) == []
    assert _drift(env) == []


@pytest.mark.asyncio
async def test_owner_added_again_gets_no_role(env, client):
    await _post(client, "authorized-users", {"identifier": "owner"})
    assert _held(env, OWNER) == []
    assert _drift(env) == []


def test_permissions_follow_roles(env):
    with env.factory() as s:
        gr.grant_role(s, GID, gr.STAFF, user_id=BOB)
        s.commit()
        assert deps.group_permissions(s, BOB, GID, user=SimpleNamespace(is_superadmin=False)) \
            == gr.SYSTEM_ROLES["staff"].permissions
        assert deps.group_permissions(s, OWNER, GID, user=SimpleNamespace(is_superadmin=False)) \
            == gr.ALL_PERMISSIONS
