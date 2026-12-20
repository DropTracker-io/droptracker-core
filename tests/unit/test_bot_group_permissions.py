"""Bot commands check group permissions (suggestion #275, phase 4).

``commands.utils.has_group_permission`` is what /add-group-points,
/remove-group-points, /group-points-audit, /sync-wom and the clan chat bridge
commands ask. The rules themselves (owner, legacy list, roles, linked Discord
roles) are covered in test_group_roles_api; this pins the wiring.
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
from types import SimpleNamespace

# The commands package pulls in the whole bot; load just this module.
_spec = importlib.util.spec_from_file_location(
    "_commands_utils_under_test",
    pathlib.Path(__file__).resolve().parents[2] / "commands" / "utils.py",
)
cu = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cu)


def _ctx(perms=0, role_ids=("1",), author_id=42):
    author = SimpleNamespace(id=author_id, _role_ids=list(role_ids))
    return SimpleNamespace(author_permissions=perms, author=author)


def test_discord_administrator_always_may(monkeypatch):
    monkeypatch.setattr(cu, "bot_group_permissions", lambda *a: (_ for _ in ()).throw(AssertionError("no DB")))
    assert asyncio.run(cu.has_group_permission(_ctx(perms=0x8), SimpleNamespace(group_id=5), "points.manage"))


def test_roles_decide_otherwise(monkeypatch):
    seen = {}

    def fake(discord_id, group_id, role_ids):
        seen.update(discord_id=discord_id, group_id=group_id, role_ids=role_ids)
        return frozenset({"points.manage"})

    monkeypatch.setattr(cu, "bot_group_permissions", fake)
    ctx = _ctx(role_ids=(111, 222))
    assert asyncio.run(cu.has_group_permission(ctx, SimpleNamespace(group_id=5), "points.manage"))
    assert not asyncio.run(cu.has_group_permission(ctx, 5, "members.manage"))
    assert seen == {"discord_id": 42, "group_id": 5, "role_ids": ["111", "222"]}


def test_no_group_means_no(monkeypatch):
    monkeypatch.setattr(cu, "bot_group_permissions", lambda *a: frozenset({"points.manage"}))
    assert not asyncio.run(cu.has_group_permission(_ctx(), None, "points.manage"))


def test_member_role_ids_falls_back_to_roles():
    member = SimpleNamespace(roles=[SimpleNamespace(id=7), SimpleNamespace(id=8)])
    assert cu.member_role_ids(member) == ["7", "8"]
