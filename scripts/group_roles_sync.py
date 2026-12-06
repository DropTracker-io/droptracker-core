"""Backfill group roles from the legacy grants, and report drift (web172a).

Phase 1 of suggestion #275 writes roles beside the legacy grants. This script
brings existing groups in and proves the two stores agree:

    ./venv/bin/python -m scripts.group_roles_sync            # dry run: plan + drift
    ./venv/bin/python -m scripts.group_roles_sync --apply    # write the backfill
    ./venv/bin/python -m scripts.group_roles_sync --group 126

Mapping (the owner row in group_admins stays as it is and gets no role):
  * group_admins role='admin'            -> Admin role, by user_id
  * group_event_managers (non-admins)    -> Event manager role, by user_id
  * authed_users IDs with no web grant   -> Admin role, pending (Discord ID only)

Idempotent: rows that already exist are left alone. The drift report compares
what each store says a person may do (admin, event manager, pending bot-only
admin), so it reads zero once the backfill has run and the dual-writes hold.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field

from sqlalchemy import text


@dataclass
class LegacyView:
    owner: int | None
    admins: set[int]                 # user_ids with a non-owner group_admins row
    managers: set[int]               # event managers who are not owner/admin
    pending: set[str]                # authed_users IDs with no web grant behind them


@dataclass
class RoleView:
    admins: set[int] = field(default_factory=set)
    managers: set[int] = field(default_factory=set)
    pending: set[str] = field(default_factory=set)   # Admin rows without user_id


def legacy_view(owner, admin_ids, manager_ids, authed_ids, granted_discord_ids) -> LegacyView:
    """Pure: what the legacy stores grant. ``granted_discord_ids`` are the
    Discord IDs of everyone holding a group_admins row (owner included)."""
    admins = set(admin_ids) - ({owner} if owner is not None else set())
    managers = set(manager_ids) - admins - ({owner} if owner is not None else set())
    pending = {str(d) for d in authed_ids} - {str(d) for d in granted_discord_ids}
    return LegacyView(owner=owner, admins=admins, managers=managers, pending=pending)


def drift(legacy: LegacyView, roles: RoleView) -> list[str]:
    """Pure: human-readable differences, empty when the stores agree.

    Event-manager capability follows from Admin too, so a person who is an
    admin on both sides is never reported for the manager column.
    """
    out = []
    for label, a, b in (("admin", legacy.admins, roles.admins),
                        ("pending admin", legacy.pending, roles.pending)):
        for x in sorted(a - b, key=str):
            out.append(f"{label} {x}: legacy only")
        for x in sorted(b - a, key=str):
            out.append(f"{label} {x}: roles only")
    lm = legacy.managers - roles.admins
    rm = roles.managers - legacy.admins
    for x in sorted(lm - rm):
        out.append(f"event manager {x}: legacy only")
    for x in sorted(rm - lm):
        out.append(f"event manager {x}: roles only")
    return out


def _load(s, gid: int):
    from web_api.admin_grants import parse_authed_ids

    owner = s.execute(text(
        "SELECT user_id FROM group_admins WHERE group_id=:g AND role='owner'"), {"g": gid}).scalar()
    admin_rows = s.execute(text(
        "SELECT ga.user_id, u.discord_id FROM group_admins ga "
        "LEFT JOIN users u ON u.user_id = ga.user_id WHERE ga.group_id=:g"), {"g": gid}).all()
    managers = s.execute(text(
        "SELECT em.user_id, u.discord_id FROM group_event_managers em "
        "LEFT JOIN users u ON u.user_id = em.user_id WHERE em.group_id=:g"), {"g": gid}).all()
    raw = s.execute(text(
        "SELECT COALESCE(NULLIF(config_value,''), long_value) FROM group_configurations "
        "WHERE group_id=:g AND config_key='authed_users' ORDER BY id LIMIT 1"), {"g": gid}).scalar()
    authed = parse_authed_ids(raw)
    legacy = legacy_view(
        owner,
        [r.user_id for r in admin_rows],
        [r.user_id for r in managers],
        authed,
        [r.discord_id for r in admin_rows if r.discord_id],
    )
    discord_of = {r.user_id: (str(r.discord_id) if r.discord_id else None)
                  for r in list(admin_rows) + list(managers)}
    return legacy, discord_of


def _roles(s, gid: int) -> RoleView:
    rows = s.execute(text(
        "SELECT r.system_key, m.user_id, m.discord_id FROM group_role_members m "
        "JOIN group_roles r ON r.id = m.role_id WHERE m.group_id=:g"), {"g": gid}).all()
    v = RoleView()
    for key, uid, did in rows:
        if key == "admin":
            if uid is not None:
                v.admins.add(int(uid))
            elif did:
                v.pending.add(str(did))
        elif key == "event_manager" and uid is not None:
            v.managers.add(int(uid))
    return v


def _group_ids(s, only: int | None) -> list[int]:
    if only is not None:
        return [only]
    return sorted(set(s.execute(text(
        "SELECT group_id FROM group_admins WHERE role='admin' "
        "UNION SELECT group_id FROM group_event_managers "
        "UNION SELECT group_id FROM group_configurations WHERE config_key='authed_users' "
        "UNION SELECT group_id FROM group_role_members"
    )).scalars().all()) & set(s.execute(text("SELECT group_id FROM `groups`")).scalars().all()))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true", help="write the backfill")
    ap.add_argument("--group", type=int, default=None)
    ap.add_argument("--quiet", action="store_true", help="only totals and drift")
    args = ap.parse_args(argv)

    from db import group_roles as gr
    from db.models import Session

    s = Session()
    totals = {"groups": 0, "admin": 0, "event_manager": 0, "pending": 0}
    drifted = 0
    try:
        for gid in _group_ids(s, args.group):
            legacy, discord_of = _load(s, gid)
            have = _roles(s, gid)
            todo_admin = sorted(legacy.admins - have.admins)
            todo_mgr = sorted(legacy.managers - have.managers - have.admins)
            todo_pending = sorted(legacy.pending - have.pending)
            if todo_admin or todo_mgr or todo_pending:
                totals["groups"] += 1
                totals["admin"] += len(todo_admin)
                totals["event_manager"] += len(todo_mgr)
                totals["pending"] += len(todo_pending)
                if not args.quiet:
                    print(f"group {gid}: +admin {todo_admin} +event_manager {todo_mgr} "
                          f"+pending {todo_pending}")
                if args.apply:
                    for uid in todo_admin:
                        gr.grant_role(s, gid, gr.ADMIN, user_id=uid, discord_id=discord_of.get(uid))
                    for uid in todo_mgr:
                        gr.grant_role(s, gid, gr.EVENT_MANAGER, user_id=uid,
                                      discord_id=discord_of.get(uid))
                    for did in todo_pending:
                        gr.grant_role(s, gid, gr.ADMIN, discord_id=did)
                    s.commit()
                    have = _roles(s, gid)
            if args.apply or not (todo_admin or todo_mgr or todo_pending):
                problems = drift(legacy, have)
                if problems:
                    drifted += 1
                    print(f"DRIFT group {gid}: " + "; ".join(problems))
        mode = "applied" if args.apply else "dry run"
        print(f"\n{mode}: {totals['groups']} groups to backfill, +{totals['admin']} admin, "
              f"+{totals['event_manager']} event manager, +{totals['pending']} pending; "
              f"{drifted} groups with drift")
        return 1 if drifted else 0
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


if __name__ == "__main__":
    sys.exit(main())
