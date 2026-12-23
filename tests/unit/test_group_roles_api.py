"""Members & Roles API (suggestion #275, phase 3).

Drives web_api/routes/group_roles.py over SQLite with the real models and the
real permission checks in web_api.deps, so "who may hand out what" is tested
end to end rather than against stubs.
"""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import LONGTEXT, TINYINT
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import web_api.deps as deps
import web_api.routes.group_roles as grr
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


@compiles(TINYINT, "sqlite")
def _tinyint_on_sqlite(type_, compiler, **kw):
    return "INTEGER"


@compiles(LONGTEXT, "sqlite")
def _longtext_on_sqlite(type_, compiler, **kw):
    return "TEXT"


GID = 5
# user_id 0 is a real account; the owner being 0 keeps truthiness bugs honest.
OWNER, ADMIN, ALICE, BOB = 0, 6, 7, 8
NAMES = {OWNER: "owner", ADMIN: "admin", ALICE: "alice", BOB: "bob"}
DID = {uid: f"{uid + 1}00000000000000000" for uid in NAMES}
PENDING_DID = "950000000000000000"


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
        for uid, name in NAMES.items():
            s.execute(sa.insert(User.__table__).values(
                user_id=uid, discord_id=DID[uid], username=name, auth_token="x"))
        s.add(GroupAdmin(group_id=GID, user_id=OWNER, role="owner"))
        s.add(GroupAdmin(group_id=GID, user_id=ADMIN, role="admin"))
        s.flush()
        gr.grant_role(s, GID, gr.ADMIN, user_id=ADMIN)
        s.commit()

    @contextmanager
    def _db_session():
        s = factory()
        try:
            yield s
        finally:
            s.close()

    state = SimpleNamespace(factory=factory, user=OWNER)
    load = lambda s, uid: SimpleNamespace(user_id=uid, is_superadmin=False)  # noqa: E731
    monkeypatch.setattr(grr, "db_session", _db_session)
    monkeypatch.setattr(grr, "current_user_id", lambda: state.user)
    monkeypatch.setattr(grr, "load_user", load)
    monkeypatch.setattr(deps, "load_user", load)
    monkeypatch.setattr(grr, "manageable_guild_ids", lambda uid: set())
    # No linked Discord server unless a test says so (the `guild` fixture).
    monkeypatch.setattr(grr, "_guild_roles", lambda s, gid: (None, [], False))
    return state


@pytest.fixture()
def client():
    import web_api

    return web_api.create_app().test_client()


URL = f"/api/v1/groups/{GID}/roles"


def _role(body, name):
    return next(r for r in body["roles"] if r["name"] == name)


def _holders(body, name):
    return sorted(h["username"] or h["discord_id"] for h in _role(body, name)["members"])


async def _create(client, name, perms):
    return await client.post(URL, json={"name": name, "permissions": perms})


async def _grant(client, role_id, who):
    return await client.post(f"{URL}/{role_id}/members", json={"identifier": who})


class TestRead:
    async def test_lists_system_roles_admin_first_with_catalog(self, client, env):
        r = await client.get(URL)
        assert r.status_code == 200
        body = await r.get_json()
        assert [x["system_key"] for x in body["roles"]] == ["admin", "staff", "event_manager"]
        assert _holders(body, "Admin") == ["admin"]
        assert {c["key"] for c in body["catalog"]} == set(gr.ALL_PERMISSIONS)
        assert body["viewer"]["is_owner"] is True
        assert body["owner_user_id"] == OWNER
        admin = _role(body, "Admin")
        assert admin["locked"] is True and admin["can_assign"] is False

    async def test_first_read_saves_the_system_roles(self, client, env):
        # A group that has never had roles: the ids the page shows must be
        # real rows, or granting one 404s ("That role doesn't exist").
        fresh = 9
        with env.factory() as s:
            s.add(GroupAdmin(group_id=fresh, user_id=OWNER, role="owner"))
            s.commit()
        body = await (await client.get(f"/api/v1/groups/{fresh}/roles")).get_json()
        em = _role(body, "Event manager")["id"]
        r = await client.post(f"/api/v1/groups/{fresh}/roles/{em}/members", json={"identifier": "bob"})
        assert r.status_code == 200
        assert _holders(await r.get_json(), "Event manager") == ["bob"]

    async def test_needs_roles_manage(self, client, env):
        env.user = ALICE
        assert (await client.get(URL)).status_code == 403


class TestCustomRoles:
    async def test_owner_creates_and_hands_out_a_role(self, client, env):
        body = await (await _create(client, "Bank helper", ["bank.view", "bank.manage"])).get_json()
        role = _role(body, "Bank helper")
        assert role["permissions"] == ["bank.manage", "bank.view"]
        body = await (await _grant(client, role["id"], "alice")).get_json()
        assert _holders(body, "Bank helper") == ["alice"]
        with env.factory() as s:
            assert gr.user_permissions(s, GID, ALICE) == frozenset({"bank.view", "bank.manage"})
            assert s.query(AuditLog).filter_by(action="group.role.grant").count() == 1

    async def test_names_are_unique_case_insensitively(self, client, env):
        await _create(client, "Recruiter", ["members.view"])
        r = await _create(client, "recruiter", ["members.view"])
        assert r.status_code == 409

    async def test_unknown_permission_is_refused(self, client, env):
        r = await _create(client, "Odd", ["billing.manage"])
        assert r.status_code == 422

    async def test_admin_cannot_make_a_role_that_manages_roles(self, client, env):
        env.user = ADMIN
        r = await _create(client, "Deputy", ["roles.manage", "members.view"])
        assert r.status_code == 403
        r = await _create(client, "Greeter", ["members.view"])
        assert r.status_code == 200

    async def test_role_manager_only_hands_out_what_they_hold(self, client, env):
        body = await (await _create(client, "Recruiter", ["roles.manage", "members.view"])).get_json()
        await _grant(client, _role(body, "Recruiter")["id"], "alice")
        env.user = ALICE
        body = await (await client.get(URL)).get_json()
        staff = _role(body, "Staff")
        assert staff["can_assign"] is False
        assert (await _grant(client, staff["id"], "bob")).status_code == 403
        # Their own role carries roles.manage: only the owner gives that out.
        assert (await _grant(client, _role(body, "Recruiter")["id"], "bob")).status_code == 403

    async def test_rename_recolour_and_change_permissions(self, client, env):
        body = await (await _create(client, "Helpers", ["members.view"])).get_json()
        rid = _role(body, "Helpers")["id"]
        r = await client.patch(f"{URL}/{rid}", json={
            "name": "Clan helpers", "color": "#C9A227", "permissions": ["members.view", "bank.view"]})
        body = await r.get_json()
        role = _role(body, "Clan helpers")
        assert role["color"] == "#c9a227"
        assert role["permissions"] == ["bank.view", "members.view"]

    async def test_built_in_roles_keep_their_names_and_admin_is_locked(self, client, env):
        body = await (await client.get(URL)).get_json()
        staff = _role(body, "Staff")
        r = await client.patch(f"{URL}/{staff['id']}", json={"name": "Officers"})
        assert r.status_code == 409
        r = await client.patch(f"{URL}/{_role(body, 'Admin')['id']}", json={"permissions": []})
        assert r.status_code == 409
        # Staff's permissions are the group's to tune.
        r = await client.patch(f"{URL}/{staff['id']}", json={"permissions": ["members.view"]})
        assert _role(await r.get_json(), "Staff")["permissions"] == ["members.view"]

    async def test_deleting_a_role_removes_its_holders(self, client, env):
        body = await (await _create(client, "Temp", ["members.view"])).get_json()
        rid = _role(body, "Temp")["id"]
        await _grant(client, rid, "alice")
        r = await client.delete(f"{URL}/{rid}")
        assert r.status_code == 200
        with env.factory() as s:
            assert s.query(GroupRoleMember).filter_by(role_id=rid).count() == 0
            assert gr.user_permissions(s, GID, ALICE) == frozenset()

    async def test_built_in_roles_cannot_be_deleted(self, client, env):
        body = await (await client.get(URL)).get_json()
        assert (await client.delete(f"{URL}/{_role(body, 'Staff')['id']}")).status_code == 409

    async def test_reorder_keeps_admin_first(self, client, env):
        body = await (await _create(client, "Zed", ["members.view"])).get_json()
        ids = [r["id"] for r in body["roles"] if r["system_key"] != "admin"]
        body = await (await client.put(f"{URL}/order", json={"ids": list(reversed(ids))})).get_json()
        assert [r["name"] for r in body["roles"]] == ["Admin", "Zed", "Event manager", "Staff"]
        bad = await client.put(f"{URL}/order", json={"ids": ids[:1]})
        assert bad.status_code == 422


class TestAssignment:
    async def test_a_covered_role_is_refused_and_a_superset_replaces(self, client, env):
        body = await (await client.get(URL)).get_json()
        staff = _role(body, "Staff")["id"]
        body = await (await _create(client, "Senior staff",
                                    sorted(gr.SYSTEM_ROLES["staff"].permissions | {"bank.manage"}))).get_json()
        senior = _role(body, "Senior staff")["id"]
        await _grant(client, staff, "alice")
        body = await (await _grant(client, senior, "alice")).get_json()
        assert _holders(body, "Senior staff") == ["alice"] and _holders(body, "Staff") == []
        r = await _grant(client, staff, "alice")
        assert r.status_code == 409
        assert (await r.get_json())["covered_by"] == "Senior staff"

    async def test_admin_role_goes_through_ownership_flow(self, client, env):
        body = await (await client.get(URL)).get_json()
        assert (await _grant(client, _role(body, "Admin")["id"], "alice")).status_code == 409

    async def test_owner_holds_no_roles(self, client, env):
        body = await (await client.get(URL)).get_json()
        assert (await _grant(client, _role(body, "Staff")["id"], "owner")).status_code == 409

    async def test_event_manager_mirrors_the_legacy_table(self, client, env):
        body = await (await client.get(URL)).get_json()
        em = _role(body, "Event manager")["id"]
        await _grant(client, em, "bob")
        with env.factory() as s:
            assert s.query(GroupEventManager).filter_by(group_id=GID, user_id=BOB).count() == 1
        r = await client.delete(f"{URL}/{em}/members", json={"user_id": BOB})
        assert r.status_code == 200
        with env.factory() as s:
            assert s.query(GroupEventManager).count() == 0

    async def test_pending_by_discord_id(self, client, env):
        body = await (await client.get(URL)).get_json()
        staff = _role(body, "Staff")["id"]
        body = await (await _grant(client, staff, PENDING_DID)).get_json()
        holder = _role(body, "Staff")["members"][0]
        assert holder == {"user_id": None, "discord_id": PENDING_DID, "username": None, "pending": True}
        r = await client.delete(f"{URL}/{staff}/members", json={"discord_id": PENDING_DID})
        assert r.status_code == 200

    async def test_unknown_username_is_404(self, client, env):
        body = await (await client.get(URL)).get_json()
        assert (await _grant(client, _role(body, "Staff")["id"], "nobody")).status_code == 404


# ── Phase 4: Discord role links + the bot's view ─────────────────────────────

GUILD = "555000000000000000"
D_HELPERS, D_OFFICERS = "111000000000000001", "111000000000000002"


@pytest.fixture()
def guild(monkeypatch):
    roles = [{"id": D_HELPERS, "name": "Helpers"}, {"id": D_OFFICERS, "name": "Officers"}]
    monkeypatch.setattr(grr, "_guild_roles", lambda s, gid: (GUILD, roles, False))


class TestDiscordLinks:
    async def test_off_by_default_and_lists_server_roles(self, client, env, guild):
        body = await (await client.get(URL)).get_json()
        assert body["discord_links"]["enabled"] is False
        assert [r["id"] for r in body["discord_links"]["roles"]] == [D_HELPERS, D_OFFICERS]
        assert all(r["discord_role_id"] is None for r in body["roles"])

    async def test_link_and_enable(self, client, env, guild):
        body = await (await client.get(URL)).get_json()
        staff = _role(body, "Staff")["id"]
        r = await client.put(f"{URL}/discord-links", json={"enabled": True, "links": {str(staff): D_HELPERS}})
        body = await r.get_json()
        assert body["discord_links"]["enabled"] is True
        assert _role(body, "Staff")["discord_role_id"] == D_HELPERS
        r = await client.put(f"{URL}/discord-links", json={"links": {str(staff): None}})
        assert _role(await r.get_json(), "Staff")["discord_role_id"] is None

    async def test_unknown_discord_role_refused(self, client, env, guild):
        body = await (await client.get(URL)).get_json()
        staff = _role(body, "Staff")["id"]
        r = await client.put(f"{URL}/discord-links", json={"links": {str(staff): "123456789012345678"}})
        assert r.status_code == 422
        r = await client.put(f"{URL}/discord-links", json={"links": {str(staff): GUILD}})
        assert r.status_code == 422

    async def test_only_the_owner_links_admin(self, client, env, guild):
        body = await (await client.get(URL)).get_json()
        admin_role = _role(body, "Admin")["id"]
        env.user = ADMIN
        r = await client.put(f"{URL}/discord-links", json={"links": {str(admin_role): D_OFFICERS}})
        assert r.status_code == 403
        env.user = OWNER
        r = await client.put(f"{URL}/discord-links", json={"links": {str(admin_role): D_OFFICERS}})
        assert r.status_code == 200

    async def test_deleting_a_role_drops_its_link(self, client, env, guild):
        body = await (await _create(client, "Temp", ["members.view"])).get_json()
        rid = _role(body, "Temp")["id"]
        await client.put(f"{URL}/discord-links", json={"links": {str(rid): D_HELPERS}})
        await client.delete(f"{URL}/{rid}")
        with env.factory() as s:
            assert gr.load_links(s, GID)["links"] == {}


class TestBotPermissions:
    def test_owner_and_legacy_list_hold_everything(self, env):
        with env.factory() as s:
            assert gr.bot_permissions(s, GID, DID[OWNER]) == gr.ALL_PERMISSIONS
            s.add(GroupConfiguration(group_id=GID, config_key="authed_users",
                                     config_value=f'["{DID[BOB]}"]'))
            s.flush()
            assert gr.bot_permissions(s, GID, DID[BOB]) == gr.ALL_PERMISSIONS
            assert gr.bot_permissions(s, GID, DID[ALICE]) == frozenset()

    def test_roles_count_including_pending_rows(self, env):
        with env.factory() as s:
            gr.grant_role(s, GID, gr.STAFF, user_id=ALICE)
            gr.grant_role(s, GID, gr.EVENT_MANAGER, discord_id=PENDING_DID)
            s.flush()
            assert gr.bot_permissions(s, GID, DID[ALICE]) == gr.SYSTEM_ROLES["staff"].permissions
            assert "events.manage" in gr.bot_permissions(s, GID, PENDING_DID)

    def test_linked_discord_roles_count_only_when_enabled(self, env):
        with env.factory() as s:
            staff = gr.ensure_system_roles(s, GID)[gr.STAFF]
            gr.save_links(s, GID, {"enabled": False, "links": {str(staff.id): D_HELPERS}})
            assert gr.bot_permissions(s, GID, DID[BOB], [D_HELPERS]) == frozenset()
            gr.save_links(s, GID, {"enabled": True, "links": {str(staff.id): D_HELPERS}})
            assert gr.bot_permissions(s, GID, DID[BOB], [D_HELPERS]) == gr.SYSTEM_ROLES["staff"].permissions
            assert gr.bot_permissions(s, GID, DID[BOB], [D_OFFICERS]) == frozenset()

    def test_no_discord_id_holds_nothing(self, env):
        with env.factory() as s:
            assert gr.bot_permissions(s, GID, None) == frozenset()
