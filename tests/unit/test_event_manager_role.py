"""Event Manager role (web64a): the group-scoped event-editing grant.

Pins the new authorization predicates — ``deps.is_event_manager`` /
``deps.assert_event_editor`` — and that the event gates
(``events._is_event_admin`` / ``_assert_event_admin``) admit an event manager
while still rejecting a plain member and honoring the ``events`` entitlement.
Same monkeypatch-against-fakes approach as test_event_auth_modes.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import web_api.deps as deps
import web_api.entitlements as ent
import web_api.routes.events as evr
from web_api.common import ProblemException


class _Q:
    def __init__(self, result):
        self._r = result

    def filter(self, *a, **k):
        return self

    def first(self):
        return self._r

    def all(self):
        return list(self._r) if isinstance(self._r, list) else []


class _S:
    """Fake session: every query() returns the same scripted result."""

    def __init__(self, result=None):
        self._result = result

    def query(self, *a, **k):
        return _Q(self._result)


def _event(group_id=42, mode="standard"):
    return SimpleNamespace(id=1, group_id=group_id, mode=mode)


# ── is_event_manager ─────────────────────────────────────────────────────────

class TestIsEventManager:
    """Phase 2 of suggestion #275: an event manager is anyone whose group
    roles carry ``events.manage``."""

    def _perms(self, mp, perms):
        import db.group_roles as gr
        mp.setattr(gr, "user_permissions", lambda s, gid, uid: frozenset(perms))

    def test_true_when_role_grants_events_manage(self, monkeypatch):
        self._perms(monkeypatch, {"events.manage", "announcements.post"})
        assert deps.is_event_manager(_S(), 7, 42) is True

    def test_false_without_events_manage(self, monkeypatch):
        self._perms(monkeypatch, {"members.view", "bank.view"})
        assert deps.is_event_manager(_S(), 7, 42) is False

    def test_false_when_no_roles(self, monkeypatch):
        self._perms(monkeypatch, set())
        assert deps.is_event_manager(_S(), 7, 42) is False

    def test_false_without_ids(self, monkeypatch):
        self._perms(monkeypatch, {"events.manage"})
        assert deps.is_event_manager(_S(), None, 42) is False
        assert deps.is_event_manager(_S(), 7, None) is False


# ── assert_can_assign_role (suggestion #275) ────────────────────────────────

class TestAssertCanAssignRole:
    EM = frozenset({"events.manage", "announcements.post"})

    def _patch(self, mp, *, owner=False, perms=()):
        mp.setattr(deps, "load_user", lambda s, uid: "USER")
        mp.setattr(deps, "is_group_owner", lambda s, uid, gid, user=None: owner)
        mp.setattr(deps, "group_permissions",
                   lambda s, uid, gid, mg=None, user=None: frozenset(perms))

    def test_owner_may_assign_anything(self, monkeypatch):
        self._patch(monkeypatch, owner=True)
        deps.assert_can_assign_role(_S(), 7, 42, frozenset({"roles.manage"}))

    def test_admin_may_appoint_event_managers(self, monkeypatch):
        import db.group_roles as gr
        self._patch(monkeypatch, perms=gr.ALL_PERMISSIONS)
        deps.assert_can_assign_role(_S(), 7, 42, self.EM)

    def test_admin_may_not_appoint_admins(self, monkeypatch):
        import db.group_roles as gr
        self._patch(monkeypatch, perms=gr.ALL_PERMISSIONS)
        with pytest.raises(ProblemException) as ei:
            deps.assert_can_assign_role(_S(), 7, 42, gr.ALL_PERMISSIONS)
        assert ei.value.status == 403

    def test_role_manager_may_not_hand_out_what_they_lack(self, monkeypatch):
        self._patch(monkeypatch, perms={"roles.manage", "events.manage"})
        with pytest.raises(ProblemException):
            deps.assert_can_assign_role(_S(), 7, 42, self.EM)


# ── assert_event_editor ──────────────────────────────────────────────────────

class TestAssertEventEditor:
    def _patch(self, mp, *, superadmin=False, role=None, manager=False, events_ent=True):
        mp.setattr(deps, "load_user", lambda s, uid: "USER")
        mp.setattr(deps, "is_superadmin", lambda user: superadmin)
        mp.setattr(deps, "resolve_group_role", lambda s, uid, gid, mg, user=None: role)
        mp.setattr(deps, "is_event_manager", lambda s, uid, gid: manager)
        mp.setattr(ent, "resolve_group_entitlements",
                   lambda s, gid, user=None: {"events": events_ent})

    def test_superadmin_bypasses(self, monkeypatch):
        self._patch(monkeypatch, superadmin=True, events_ent=False)
        deps.assert_event_editor(_S(), 7, 42, manage_guild_ids=set())  # no raise

    def test_admin_with_entitlement_ok(self, monkeypatch):
        self._patch(monkeypatch, role="admin", events_ent=True)
        deps.assert_event_editor(_S(), 7, 42, manage_guild_ids=set())

    def test_manager_with_entitlement_ok(self, monkeypatch):
        self._patch(monkeypatch, role="member", manager=True, events_ent=True)
        deps.assert_event_editor(_S(), 7, 42, manage_guild_ids=set())

    def test_plain_member_rejected(self, monkeypatch):
        self._patch(monkeypatch, role="member", manager=False)
        with pytest.raises(ProblemException) as e:
            deps.assert_event_editor(_S(), 7, 42, manage_guild_ids=set())
        assert e.value.status == 403
        assert e.value.extra.get("code") == "event_admin_required"

    def test_none_role_rejected(self, monkeypatch):
        self._patch(monkeypatch, role=None, manager=False)
        with pytest.raises(ProblemException) as e:
            deps.assert_event_editor(_S(), 7, 42, manage_guild_ids=set())
        assert e.value.status == 403

    def test_manager_without_entitlement_rejected(self, monkeypatch):
        # The role passes, but the group lacks the events tier → still blocked.
        self._patch(monkeypatch, role="member", manager=True, events_ent=False)
        with pytest.raises(ProblemException) as e:
            deps.assert_event_editor(_S(), 7, 42, manage_guild_ids=set())
        assert e.value.status == 403
        assert e.value.extra.get("code") == "entitlement_required"


# ── the event gates admit a manager ──────────────────────────────────────────

class TestEventGatesAdmitManager:
    def _patch(self, mp, *, role=None, manager=False):
        mp.setattr(evr, "load_user", lambda s, uid: "USER")
        mp.setattr(evr, "is_superadmin", lambda user: False)
        mp.setattr(evr, "manageable_guild_ids", lambda uid: set())
        mp.setattr(evr, "resolve_group_role", lambda s, uid, gid, mg, user=None: role)
        mp.setattr(evr, "is_event_manager", lambda s, uid, gid: manager)

    def test_is_event_admin_admits_manager(self, monkeypatch):
        self._patch(monkeypatch, role="member", manager=True)
        assert evr._is_event_admin(_S(), 7, _event()) is True

    def test_is_event_admin_rejects_plain_member(self, monkeypatch):
        self._patch(monkeypatch, role="member", manager=False)
        assert evr._is_event_admin(_S(), 7, _event()) is False

    def test_assert_event_admin_admits_manager_path(self, monkeypatch):
        # Standard path delegates to assert_event_editor; confirm the manager
        # reaches it with the right args.
        seen = {}
        monkeypatch.setattr(evr, "load_user", lambda s, uid: "USER")
        monkeypatch.setattr(evr, "manageable_guild_ids", lambda uid: set())
        monkeypatch.setattr(
            evr, "assert_event_editor",
            lambda s, uid, gid, *, manage_guild_ids, user: seen.update(uid=uid, gid=gid))
        evr._assert_event_admin(_S(), 7, _event())
        assert seen == {"uid": 7, "gid": 42}


# ── the group's plan: a manager reads the entitlements, not the billing ──────

class TestManagerReadsGroupPlan:
    """GET /groups/{id}/subscription. Every Events page gates on this payload's
    entitlements; a 403 here showed managers the upgrade card even in a paid
    group, and its button led to the admin-only subscription page."""

    def _patch(self, mp, *, role, manager):
        import contextlib

        import web_api.routes.subscriptions as subs

        mp.setattr(subs, "db_session", lambda: contextlib.nullcontext(_S()))
        mp.setattr(subs, "load_user", lambda s, uid: "USER")
        mp.setattr(subs, "manageable_guild_ids", lambda uid: set())
        mp.setattr(subs, "resolve_group_role", lambda s, uid, gid, mg, user=None: role)
        mp.setattr(subs, "is_event_manager", lambda s, uid, gid: manager)
        # assert_group_admin is deps' function and resolves the role there.
        mp.setattr(deps, "resolve_group_role", lambda s, uid, gid, mg, user=None: role)
        mp.setattr(subs, "effective_group_subscription", lambda s, gid: {
            "tier": SimpleNamespace(key="gold"),
            "status": "active",
            "current_period_end": None,
            "cancel_at_period_end": False,
            "total_monthly_cents": 1500,
            "legs": [],
            "live_legs": [],
        })
        mp.setattr(subs, "resolve_group_entitlements",
                   lambda s, gid, user=None: {"events": True, "events_max_active": 3})
        mp.setattr(subs, "_serialize_group_sub",
                   lambda s, gid, entitlements=None, viewer_user_id=None: {
                       "full": True, "legs": [{"user_id": 9}], "entitlements": entitlements})
        return subs

    def test_manager_gets_tier_and_entitlements_only(self, monkeypatch):
        subs = self._patch(monkeypatch, role="member", manager=True)
        payload = subs._group_sub_for_viewer(7, 42)
        assert payload["entitlements"] == {"events": True, "events_max_active": 3}
        assert payload["tier_key"] == "gold"
        assert payload["status"] == "active"
        # An allow-list: who pays, how much and when is admin-only.
        assert set(payload) == {
            "group_id", "tier_key", "status", "provider",
            "current_period_end", "cancel_at_period_end", "entitlements",
        }
        assert payload["provider"] is None
        assert payload["current_period_end"] is None

    def test_manager_outside_any_role_still_gets_the_view(self, monkeypatch):
        # A manager who isn't in the group's roster resolves to no role at all.
        subs = self._patch(monkeypatch, role=None, manager=True)
        assert "legs" not in subs._group_sub_for_viewer(7, 42)

    def test_admin_gets_the_full_payload(self, monkeypatch):
        subs = self._patch(monkeypatch, role="admin", manager=False)
        payload = subs._group_sub_for_viewer(7, 42)
        assert payload["full"] is True
        assert payload["legs"] == [{"user_id": 9}]

    def test_admin_with_a_manager_grant_still_gets_the_full_payload(self, monkeypatch):
        subs = self._patch(monkeypatch, role="owner", manager=True)
        assert subs._group_sub_for_viewer(7, 42)["full"] is True

    def test_plain_member_rejected(self, monkeypatch):
        subs = self._patch(monkeypatch, role="member", manager=False)
        with pytest.raises(ProblemException) as e:
            subs._group_sub_for_viewer(7, 42)
        assert e.value.status == 403
        assert e.value.extra.get("code") == "group_admin_required"
