"""Clan roles in event servers (services/event_server_roles.py): naming, role
matching and the member diff. The planning is pure; the Discord side is a fake
HTTP client."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

_PATH = Path(__file__).resolve().parents[2] / "services" / "event_server_roles.py"
_spec = importlib.util.spec_from_file_location("services.event_server_roles", _PATH)
esr = importlib.util.module_from_spec(_spec)
sys.modules["services.event_server_roles"] = esr
_spec.loader.exec_module(esr)
ClanWant = esr.ClanWant


def test_names():
    assert esr.role_names("Renatus") == ("Renatus", "Renatus - Staff")
    assert esr.team_role_name("Renatus", True) == "Renatus - Roster"
    assert esr.team_role_name("Renatus", False) == "Renatus"
    base, staff = esr.role_names("x" * 120)
    assert len(base) == 100 and len(staff) == 100 and staff.endswith(" - Staff")
    assert len(esr.team_role_name("x" * 120, True)) == 100


def _wants():
    return {7: ClanWant(7, "Realists", 0x112233, base={"1", "2", "3"}, staff={"3"})}


def test_plan_roles_creates_then_keeps():
    acts = esr.plan_roles(_wants(), [], {}, set())
    assert [(a.kind, a.key, a.name) for a in acts] == [
        ("create", "7:base", "Realists"), ("create", "7:staff", "Realists - Staff"),
        ("create", "all:staff", "Clan Staff")]
    assert esr.plan_roles({}, [], {}, set()) == []  # no clans, no global role
    roles = [{"id": "10", "name": "Realists"}, {"id": "11", "name": "Realists - Staff"},
             {"id": "12", "name": "Clan Staff"}]
    acts = esr.plan_roles(_wants(), roles, {"7:base": "10", "7:staff": "11", "all:staff": "12"}, set())
    assert {a.kind for a in acts} == {"keep"}


def test_plan_roles_never_adopts_a_roster_role_by_name():
    roles = [{"id": "99", "name": "Realists"}]  # the core bot's roster role, not yet renamed
    acts = esr.plan_roles(_wants(), roles, {}, reserved={"99"})
    assert acts[0].kind == "create" and acts[0].key == "7:base"


def test_plan_roles_adopts_by_name_and_renames_by_id():
    roles = [{"id": "10", "name": "Realists"}, {"id": "11", "name": "Old Name - Staff"}]
    acts = {a.key: a for a in esr.plan_roles(_wants(), roles, {"7:staff": "11"}, set())}
    assert acts["7:base"].kind == "keep" and acts["7:base"].role_id == "10"
    assert acts["7:staff"].kind == "rename" and acts["7:staff"].name == "Realists - Staff"


def test_plan_roles_skips_integration_roles():
    roles = [{"id": "10", "name": "Realists", "managed": True}]
    acts = esr.plan_roles(_wants(), roles, {"7:base": "10"}, set())
    assert acts[0].kind == "create"


def _m(uid, roles=(), bot=False):
    return {"user": {"id": uid, "bot": bot}, "roles": list(roles)}


def test_plan_members_adds_and_strips_only_managed_roles():
    rm = {"7:base": "10", "7:staff": "11"}
    members = [_m("1"), _m("3", ["10"]), _m("4", ["10", "11", "500"]), _m("5", ["10"], bot=True)]
    plan = esr.plan_members(_wants(), rm, members, managed_role_ids={"10", "11"})
    assert sorted(plan.adds) == [("1", "10"), ("3", "11")]
    assert sorted(plan.removes) == [("4", "10"), ("4", "11")]  # 500 is not ours


def test_plan_members_caps_removals():
    rm = {"7:base": "10"}
    members = [_m(str(100 + i), ["10"]) for i in range(5)]
    plan = esr.plan_members({7: ClanWant(7, "Realists")}, rm, members, {"10"}, max_removals=2)
    assert len(plan.removes) == 2 and plan.held_back == 3


class _Http:
    def __init__(self, roles):
        self.roles = roles
        self.calls = []

    async def get_roles(self, gid):
        return self.roles

    async def create_guild_role(self, gid, payload, reason=None):
        rid = str(1000 + len(self.calls))
        self.calls.append(("create", payload["name"], payload["permissions"]))
        return {"id": rid}

    async def modify_guild_role(self, gid, rid, payload, reason=None):
        self.calls.append(("modify", rid, payload))

    async def get_guild_channels(self, gid):
        return getattr(self, "channels", [])

    async def edit_channel_permission(self, cid, rid, perm_type, allow=0, deny=0, reason=None):
        self.calls.append(("perm", cid, rid, allow, deny))

    async def add_guild_member_role(self, gid, uid, rid, reason=None):
        self.calls.append(("add", uid, rid))

    async def remove_guild_member_role(self, gid, uid, rid, reason=None):
        self.calls.append(("remove", uid, rid))


class _Redis:
    def __init__(self):
        self.h = {}

    def hgetall(self, k):
        return dict(self.h.get(k, {}))

    def hset(self, k, mapping):
        self.h.setdefault(k, {}).update(mapping)


def test_sync_guild_end_to_end(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    http, redis = _Http([{"id": "99", "name": "Realists"}]), _Redis()

    async def members(_http, _gid):
        return [_m("1"), _m("3"), _m("8", ["99"])]

    stats = asyncio.run(esr.sync_guild(http, redis, "g", _wants(), {"99": "Realists"}, members))
    assert stats["created"] == 3 and stats["added"] == 4  # 1, 3 base; 3 staff + Clan Staff and stats["removed"] == 0
    creates = [c for c in http.calls if c[0] == "create"]
    assert all(c[2] == "0" for c in creates)  # no permissions on the new roles
    # The roster role 99 was never taken from anyone, only shown separately.
    assert not any(c[0] == "remove" for c in http.calls)
    assert ("modify", "99", {"hoist": True, "name": "Realists - Roster"}) in http.calls
    assert stats["roster_fixed"] == 1
    assert set(redis.h[esr.ROLE_MAP_KEY.format("g")]) == {"7:base", "7:staff", "all:staff"}


async def _no_sleep(*_a, **_k):
    return None


def test_signature_changes_with_membership():
    a = {"g": _wants()}
    b = {"g": _wants()}
    b["g"][7].base.add("9")
    assert esr.wants_signature(a) != esr.wants_signature(b)


def test_roster_role_fixes():
    roles = [{"id": "1", "name": "A - Roster", "hoist": False},
             {"id": "2", "name": "B - Roster", "hoist": True},
             {"id": "3", "name": "C", "hoist": True},
             {"id": "4", "name": "D", "hoist": False}]
    fixes = dict(esr.roster_role_fixes(roles, {"1": "A", "2": "B", "3": "C"}))
    assert fixes == {"1": {"hoist": True}, "3": {"name": "C - Roster"}}


def test_role_step_errors_survive_the_member_step(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    class _Refusing(_Http):
        async def modify_guild_role(self, gid, rid, payload, reason=None):
            raise RuntimeError("403 Missing Permissions")

    http, redis = _Refusing([{"id": "99", "name": "Realists"}]), _Redis()

    async def members(_http, _gid):
        return []

    stats = asyncio.run(esr.sync_guild(http, redis, "g", _wants(), {"99": "Realists"}, members))
    assert stats["errors"] == 1 and stats["roster_fixed"] == 0


# --- channel access -------------------------------------------------------------

RM = {"7:base": "10", "7:staff": "11", "8:base": "20", "8:staff": "21"}


def _access():
    return esr.ChannelAccess(staff_channel_id="500", event_staff_role_id="900",
                             team_channels={7: [("600", "text"), ("601", "voice")]})


def test_staff_see_their_own_team_channels_and_clan_staff():
    chans = [{"id": "500"}, {"id": "600"}, {"id": "601"}]
    plan = {(c, r): (a, d) for c, r, a, d in esr.plan_overwrites(_access(), RM, chans)}
    assert plan[("600", "11")] == (esr.TEXT_ALLOW, 0)
    assert plan[("601", "11")] == (esr.VOICE_ALLOW, 0)
    assert ("600", "21") not in plan  # clan 8's staff don't see clan 7's channel
    assert {r for c, r in plan if c == "500"} == {"11", "21", "900"}


def test_overwrites_are_additive_and_skipped_when_present():
    chans = [{"id": "500", "permission_overwrites": [
                 {"id": "11", "type": 0, "allow": str(esr.TEXT_ALLOW), "deny": "0"},
                 {"id": "21", "type": 0, "allow": str(1 << 15), "deny": str(esr.VIEW_CHANNEL | 1 << 6)}]},
             {"id": "600"}, {"id": "601"}]
    plan = {(c, r): (a, d) for c, r, a, d in esr.plan_overwrites(_access(), RM, chans)}
    assert ("500", "11") not in plan
    assert plan[("500", "21")] == ((1 << 15) | esr.TEXT_ALLOW, 1 << 6)  # keeps its own bits


def test_missing_channels_are_ignored():
    assert esr.plan_overwrites(_access(), RM, []) == []


def test_sync_guild_writes_overwrites(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    http, redis = _Http([{"id": "10", "name": "Realists"}, {"id": "11", "name": "Realists - Staff"}]), _Redis()
    redis.h[esr.ROLE_MAP_KEY.format("g")] = {"7:base": "10", "7:staff": "11"}
    http.channels = [{"id": "600"}]

    async def members(_http, _gid):
        return []

    acc = esr.ChannelAccess(team_channels={7: [("600", "text")]})
    stats = asyncio.run(esr.sync_guild(http, redis, "g", _wants(), {}, members, acc))
    assert stats["overwrites"] == 1 and ("perm", "600", "11", esr.TEXT_ALLOW, 0) in http.calls


def test_clan_staff_role_goes_to_every_clans_staff():
    wants = {7: ClanWant(7, "Realists", base={"1", "3"}, staff={"3"}),
             8: ClanWant(8, "Renatus", base={"4", "5"}, staff={"5"})}
    rm = {"7:base": "10", "7:staff": "11", "8:base": "20", "8:staff": "21", "all:staff": "30"}
    members = [_m("1"), _m("3"), _m("5"), _m("6", ["30"])]
    plan = esr.plan_members(wants, rm, members, managed_role_ids=set(rm.values()))
    assert ("3", "30") in plan.adds and ("5", "30") in plan.adds and ("1", "30") not in plan.adds
    assert ("6", "30") in plan.removes  # no longer anyone's staff


def test_clan_staff_role_sees_clan_staff_channel():
    acc = esr.ChannelAccess(staff_channel_id="500")
    plan = esr.plan_overwrites(acc, {"7:staff": "11", "all:staff": "30"}, [{"id": "500"}])
    assert {r for _c, r, _a, _d in plan} == {"11", "30"}
