"""Group roles and permissions (web172a, suggestion #275, phase 1).

Pins the owner's rules (2026-12-06): the owner holds no roles, a person may
hold several roles but never a redundant one, a wider role replaces a narrower
one, only the owner hands out roles that can manage roles, and Admin is always
the whole catalog. The service functions run against the real models on
in-memory SQLite, so unique keys and joins behave for real.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from db import group_roles as gr
from db.models import GroupAdmin, GroupEventManager, GroupRole, GroupRoleMember
from scripts import group_roles_sync as sync

GID = 42
OWNER, ALICE, BOB = 1, 2, 3

F = frozenset


# ── catalog and pure rules ───────────────────────────────────────────────────

class TestCatalog:
    def test_owner_only_powers_are_not_in_the_catalog(self):
        assert not (gr.OWNER_ONLY & gr.ALL_PERMISSIONS)

    def test_defaults(self):
        assert gr.SYSTEM_ROLES[gr.ADMIN].permissions == gr.ALL_PERMISSIONS
        assert gr.SYSTEM_ROLES[gr.STAFF].permissions == F({"members.view", "bank.view",
                                                           "submissions.view"})
        # Phase 1 mirrors today's event manager exactly.
        assert gr.SYSTEM_ROLES[gr.EVENT_MANAGER].permissions == F({"events.manage", "announcements.post"})

    def test_bank_manage_is_its_own_permission(self):
        assert "bank.manage" in gr.ALL_PERMISSIONS
        assert "bank.manage" not in gr.SYSTEM_ROLES[gr.STAFF].permissions

    def test_clean_drops_unknown_and_owner_only(self):
        assert gr.clean_permissions(["bank.view", "nope", "billing.manage"]) == F({"bank.view"})

    def test_parse(self):
        assert gr.parse_permissions(None) is None
        assert gr.parse_permissions("") is None
        assert gr.parse_permissions("not json") is None
        assert gr.parse_permissions('{"a": 1}') is None
        assert gr.parse_permissions('["bank.view", "x"]') == F({"bank.view"})
        assert gr.parse_permissions("[]") == F()

    def test_dump_is_sorted_and_clean(self):
        assert gr.dump_permissions(["members.view", "bank.view", "zzz"]) == \
            '["bank.view", "members.view"]'


class TestRolePermissions:
    def test_system_role_without_stored_value_follows_code(self):
        r = SimpleNamespace(system_key="staff", permissions=None)
        assert gr.role_permissions(r) == gr.SYSTEM_ROLES["staff"].permissions

    def test_system_role_with_stored_value_uses_it(self):
        r = SimpleNamespace(system_key="staff", permissions='["bank.manage"]')
        assert gr.role_permissions(r) == F({"bank.manage"})

    def test_admin_is_always_everything(self):
        r = SimpleNamespace(system_key="admin", permissions='["bank.view"]')
        assert gr.role_permissions(r) == gr.ALL_PERMISSIONS

    def test_custom_role(self):
        assert gr.role_permissions(SimpleNamespace(system_key=None, permissions=None)) == F()
        r = SimpleNamespace(system_key=None, permissions='["points.manage"]')
        assert gr.role_permissions(r) == F({"points.manage"})


class TestPlanAssignment:
    EM = F({"events.manage"})
    STAFF = F({"members.view", "bank.view"})

    def test_first_role(self):
        assert gr.plan_assignment({}, 1, self.EM) == gr.AssignmentPlan(ok=True)

    def test_already_held(self):
        p = gr.plan_assignment({1: self.EM}, 1, self.EM)
        assert not p.ok and p.covered_by == 1

    def test_admin_already_covers_event_manager(self):
        p = gr.plan_assignment({10: gr.ALL_PERMISSIONS}, 2, self.EM)
        assert not p.ok and p.covered_by == 10

    def test_admin_replaces_event_manager_and_staff(self):
        p = gr.plan_assignment({2: self.EM, 3: self.STAFF}, 10, gr.ALL_PERMISSIONS)
        assert p.ok and p.replaces == (2, 3)

    def test_overlapping_roles_combine(self):
        p = gr.plan_assignment({2: self.EM}, 3, self.STAFF)
        assert p.ok and p.replaces == ()

    def test_identical_permissions_are_redundant(self):
        assert not gr.plan_assignment({5: self.EM}, 6, F(self.EM)).ok


class TestCanAssign:
    ADMIN = gr.ALL_PERMISSIONS

    def test_owner_gives_anything(self):
        assert gr.can_assign(F(), True, gr.ALL_PERMISSIONS)

    def test_admin_appoints_event_managers_and_staff(self):
        assert gr.can_assign(self.ADMIN, False, F({"events.manage"}))
        assert gr.can_assign(self.ADMIN, False, gr.SYSTEM_ROLES["staff"].permissions)

    def test_admin_cannot_appoint_admins(self):
        # web86a: only the owner changes who administers the group.
        assert not gr.can_assign(self.ADMIN, False, gr.ALL_PERMISSIONS)

    def test_no_roles_manage_no_assigning(self):
        assert not gr.can_assign(F({"events.manage"}), False, F({"events.manage"}))

    def test_cannot_hand_out_what_you_lack(self):
        actor = F({"roles.manage", "events.manage"})
        assert gr.can_assign(actor, False, F({"events.manage"}))
        assert not gr.can_assign(actor, False, F({"events.manage", "bank.manage"}))


class TestRedundantRows:
    def test_narrower_dropped(self):
        assert gr.redundant_rows([(1, F({"a"})), (2, F({"a", "b"}))]) == {1}

    def test_identical_keeps_oldest(self):
        assert gr.redundant_rows([(1, F({"a"})), (2, F({"a"}))]) == {2}

    def test_disjoint_kept(self):
        assert gr.redundant_rows([(1, F({"a"})), (2, F({"b"}))]) == set()

    def test_chain(self):
        assert gr.redundant_rows([(1, F({"a"})), (2, F({"a", "b"})),
                                  (3, F({"a", "b", "c"}))]) == {1, 2}


# ── service, on real models ──────────────────────────────────────────────────

@pytest.fixture
def s():
    engine = sa.create_engine("sqlite://")
    tables = [GroupAdmin.__table__, GroupEventManager.__table__,
              GroupRole.__table__, GroupRoleMember.__table__]
    GroupRole.metadata.create_all(engine, tables=tables)
    sess = sessionmaker(bind=engine)()
    sess.add(GroupAdmin(group_id=GID, user_id=OWNER, role="owner"))
    sess.flush()
    yield sess
    sess.close()


def _held(s, user_id=None, discord_id=None):
    q = (s.query(GroupRole.system_key, GroupRoleMember.user_id, GroupRoleMember.discord_id)
         .join(GroupRoleMember, GroupRoleMember.role_id == GroupRole.id)
         .filter(GroupRoleMember.group_id == GID))
    if user_id is not None:
        q = q.filter(GroupRoleMember.user_id == user_id)
    if discord_id is not None:
        q = q.filter(GroupRoleMember.discord_id == discord_id)
    return sorted(k for k, _u, _d in q.all())


class TestService:
    def test_system_roles_created_once(self, s):
        a = gr.ensure_system_roles(s, GID)
        b = gr.ensure_system_roles(s, GID)
        assert set(a) == {"admin", "staff", "event_manager"}
        assert {k: r.id for k, r in a.items()} == {k: r.id for k, r in b.items()}
        assert s.query(GroupRole).count() == 3

    def test_owner_never_gets_a_role(self, s):
        res = gr.grant_role(s, GID, gr.ADMIN, user_id=OWNER)
        assert not res.changed and res.reason == "owner"
        assert _held(s, OWNER) == []

    def test_grant_and_permissions(self, s):
        assert gr.grant_role(s, GID, gr.EVENT_MANAGER, user_id=ALICE).changed
        assert gr.user_permissions(s, GID, ALICE) == F({"events.manage", "announcements.post"})

    def test_admin_on_event_manager_is_refused_as_covered(self, s):
        gr.grant_role(s, GID, gr.ADMIN, user_id=ALICE)
        res = gr.grant_role(s, GID, gr.EVENT_MANAGER, user_id=ALICE)
        assert not res.changed and res.reason == "covered" and res.covered_by == "Admin"
        assert _held(s, ALICE) == ["admin"]

    def test_admin_replaces_event_manager(self, s):
        gr.grant_role(s, GID, gr.EVENT_MANAGER, user_id=ALICE)
        res = gr.grant_role(s, GID, gr.ADMIN, user_id=ALICE)
        assert res.changed and res.replaced == ("Event manager",)
        assert _held(s, ALICE) == ["admin"]

    def test_staff_and_event_manager_combine(self, s):
        gr.grant_role(s, GID, gr.EVENT_MANAGER, user_id=ALICE)
        gr.grant_role(s, GID, gr.STAFF, user_id=ALICE)
        assert _held(s, ALICE) == ["event_manager", "staff"]
        assert gr.user_permissions(s, GID, ALICE) == (
            gr.SYSTEM_ROLES["staff"].permissions | F({"events.manage", "announcements.post"}))

    def test_pending_then_sign_in(self, s):
        gr.grant_role(s, GID, gr.ADMIN, discord_id="555")
        assert gr.user_permissions(s, GID, BOB) == F()  # pending rows grant nothing on the web
        user = SimpleNamespace(user_id=BOB, discord_id="555")
        assert gr.activate_pending(s, GID, user) == 1
        assert gr.user_permissions(s, GID, BOB) == gr.ALL_PERMISSIONS

    def test_pending_admin_does_not_displace_web_event_manager(self, s):
        gr.grant_role(s, GID, gr.EVENT_MANAGER, user_id=BOB, discord_id="555")
        gr.grant_role(s, GID, gr.ADMIN, discord_id="555")
        assert _held(s, BOB) == ["event_manager"]
        assert _held(s, discord_id="555") == ["admin", "event_manager"]
        # At sign-in the admin row attaches and the covered manager row goes.
        gr.activate_pending(s, GID, SimpleNamespace(user_id=BOB, discord_id="555"))
        assert _held(s, BOB) == ["admin"]

    def test_grant_by_user_upgrades_pending_row(self, s):
        gr.grant_role(s, GID, gr.ADMIN, discord_id="555")
        res = gr.grant_role(s, GID, gr.ADMIN, user_id=BOB, discord_id="555")
        assert not res.changed or res.reason == "covered"
        assert s.query(GroupRoleMember).count() == 1
        assert _held(s, BOB) == ["admin"]

    def test_duplicate_pending_row_is_dropped_not_clashing(self, s):
        gr.grant_role(s, GID, gr.ADMIN, user_id=BOB)
        # Same person also listed by Discord ID only (legacy data).
        role = gr.ensure_system_roles(s, GID)["admin"]
        s.add(GroupRoleMember(role_id=role.id, group_id=GID, discord_id="555"))
        s.flush()
        gr.activate_pending(s, GID, SimpleNamespace(user_id=BOB, discord_id="555"))
        assert s.query(GroupRoleMember).count() == 1

    def test_revoke(self, s):
        gr.grant_role(s, GID, gr.ADMIN, user_id=ALICE, discord_id="777")
        assert gr.revoke_role(s, GID, gr.ADMIN, discord_id="777") == 1
        assert _held(s, ALICE) == []

    def test_revoke_all(self, s):
        gr.grant_role(s, GID, gr.STAFF, user_id=ALICE)
        gr.grant_role(s, GID, gr.EVENT_MANAGER, user_id=ALICE)
        assert gr.revoke_all(s, GID, user_id=ALICE) == 2

    def test_groups_are_separate(self, s):
        gr.grant_role(s, GID, gr.ADMIN, user_id=ALICE)
        assert gr.user_permissions(s, GID + 1, ALICE) == F()


# ── web_api.deps.group_permissions ───────────────────────────────────────────

class TestGroupPermissions:
    @pytest.fixture(autouse=True)
    def _deps(self, monkeypatch):
        import web_api.deps as deps

        self.deps = deps
        monkeypatch.setattr(deps, "is_superadmin", lambda u: bool(getattr(u, "staff", False)))
        monkeypatch.setattr(deps, "group_owner_user_id", lambda s, gid: OWNER)
        monkeypatch.setattr(deps, "discord_perms_grant_admin", lambda s, gid: True)
        self.roles = {}
        monkeypatch.setattr(gr, "user_permissions", lambda s, gid, uid: self.roles.get(uid, F()))

        class _S:
            def query(self, *a, **k):
                class _Q:
                    def filter(self, *a, **k):
                        return self

                    def first(self):
                        return SimpleNamespace(group_id=GID, guild_id="999")
                return _Q()

        self.s = _S()

    def perms(self, uid, guilds=None, staff=False):
        return self.deps.group_permissions(self.s, uid, GID, guilds,
                                           user=SimpleNamespace(user_id=uid, staff=staff))

    def test_superadmin(self):
        assert self.perms(99, staff=True) == gr.ALL_PERMISSIONS

    def test_owner(self):
        assert self.perms(OWNER) == gr.ALL_PERMISSIONS

    def test_roles(self):
        self.roles[ALICE] = F({"events.manage"})
        assert self.perms(ALICE) == F({"events.manage"})

    def test_manage_guild_is_admin(self):
        assert self.perms(BOB, guilds={"999"}) == gr.ALL_PERMISSIONS
        assert self.perms(BOB, guilds={"123"}) == F()

    def test_manage_guild_switch_off(self, monkeypatch):
        monkeypatch.setattr(self.deps, "discord_perms_grant_admin", lambda s, gid: False)
        assert self.perms(BOB, guilds={"999"}) == F()

    def test_nobody(self):
        assert self.perms(None) == F()

    def test_has_permission_owner_only(self, monkeypatch):
        monkeypatch.setattr(self.deps, "is_group_owner", lambda s, uid, gid, user=None: uid == OWNER)
        self.roles[ALICE] = gr.ALL_PERMISSIONS
        assert self.deps.has_group_permission(self.s, OWNER, GID, "billing.manage")
        assert not self.deps.has_group_permission(self.s, ALICE, GID, "billing.manage",
                                                  user=SimpleNamespace(user_id=ALICE))

    def test_unknown_permission_raises(self):
        with pytest.raises(ValueError):
            self.deps.has_group_permission(self.s, ALICE, GID, "made.up",
                                           user=SimpleNamespace(user_id=ALICE))


# ── scripts.group_roles_sync pure parts ──────────────────────────────────────

class TestSyncDrift:
    def test_legacy_view(self):
        v = sync.legacy_view(OWNER, [OWNER, ALICE], [ALICE, BOB], ["100", "200", "300"],
                             ["100", "200"])
        assert v.admins == {ALICE}
        assert v.managers == {BOB}  # Alice is an admin, so not counted as a manager
        assert v.pending == {"300"}

    def test_agreeing_stores(self):
        legacy = sync.legacy_view(OWNER, [OWNER, ALICE], [BOB], ["300"], [])
        roles = sync.RoleView(admins={ALICE}, managers={BOB}, pending={"300"})
        assert sync.drift(legacy, roles) == []

    def test_reports_both_directions(self):
        legacy = sync.legacy_view(OWNER, [OWNER, ALICE], [BOB], [], [])
        roles = sync.RoleView(admins=set(), managers={BOB, 9}, pending={"1"})
        assert sync.drift(legacy, roles) == [
            f"admin {ALICE}: legacy only",
            "pending admin 1: roles only",
            "event manager 9: roles only",
        ]

    def test_admin_on_both_sides_is_not_a_manager_drift(self):
        # Legacy keeps a stale manager row for an admin; roles dropped it.
        legacy = sync.LegacyView(owner=OWNER, admins={ALICE}, managers=set(), pending=set())
        roles = sync.RoleView(admins={ALICE}, managers=set())
        assert sync.drift(legacy, roles) == []
