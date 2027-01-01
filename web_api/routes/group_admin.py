"""Task 10 — group management + creation wizard.

Members / hidden players / WOM sync / diagnostics (session + group admin):
  GET   /api/v1/groups/{id}/members
  GET   /api/v1/groups/{id}/hidden-players
  PATCH /api/v1/groups/{id}/hidden-players     { player_id, hidden }
  POST  /api/v1/groups/{id}/wom-sync
  GET   /api/v1/groups/{id}/diagnostics?days=7|30|90

Roles & access — one owner + N admins (web86a):
  GET    /api/v1/groups/{id}/authorized-users   (any admin: read-only roster)
  POST   /api/v1/groups/{id}/authorized-users   { identifier }            OWNER
  DELETE /api/v1/groups/{id}/authorized-users   { user_id | discord_id }  OWNER
  POST   /api/v1/groups/{id}/ownership/transfer { user_id }               OWNER
  POST   /api/v1/groups/{id}/ownership/claim    (any admin, ownerless only)
  PATCH  /api/v1/groups/{id}/admin-policy       { discord_perms_grant_admin } OWNER
  POST   /api/v1/groups/{id}/verification-code/reveal   (no active code)  OWNER*
  POST   /api/v1/groups/{id}/verification-code/reset    (active code)     OWNER*
  (* the grant-holding owner only, no superadmin bypass; staff clear a code
     via POST /api/v1/admin/groups/{id}/verification-code/clear)

Group icon (session + group admin):
  POST   /api/v1/groups/{id}/icon               multipart 'file' → { icon_url }
  DELETE /api/v1/groups/{id}/icon

Creation wizard (session):
  GET   /api/v1/groups/wom-lookup/{womId}
  GET   /api/v1/groups/guild-status/{guildId}
  POST  /api/v1/groups                          { name, wom_id, guild_id, discord_url }
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timedelta

from sqlalchemy import bindparam, func, text
from sqlalchemy.exc import IntegrityError

from quart import Blueprint, jsonify, request

from db import Group, GroupAdmin, GroupConfiguration, Guild, IgnoredPlayer, Player, User
from db import group_roles
from db.models import AuditLog, GroupEventManager, NotifiedSubmission
from utils.format import rsn_contains
from utils.redis import redis_client
from web_api.common import (
    abort_problem,
    db_session,
    money,
    parse_page,
    period_to_partition,
    player_month_total,
    private_no_store,
)
from web_api.deps import (
    DISCORD_ADMIN_POLICY_KEY,
    assert_group_admin,
    assert_can_assign_role,
    assert_group_permission,
    assert_group_owner,
    current_user_id,
    discord_perms_grant_admin,
    group_owner_user_id,
    is_group_owner,
    is_superadmin,
    json_body,
    load_user,
    manageable_guild_ids,
)

group_admin_bp = Blueprint("v1_group_admin", __name__)


def _rc():
    return getattr(redis_client, "client", None)


# --------------------------------------------------------------------------- #
# Roles & access — who may administer the group.
#
# web86a split the flat "authorized user" list into one OWNER plus N ADMINS.
# Admins configure everything about the group; only the owner changes who is on
# this list, or hands the group to somebody else. Before that split every
# authorized user could appoint and evict every other one — including the
# person who created the group — which is the escalation this closes.
#
# Two stores are kept in sync (XF-era parity):
#   * ``group_admins`` rows            → drive website roles (deps.resolve_group_role)
#   * ``authed_users`` group config    → JSON list of Discord IDs; drives the
#     Discord bot's slash-command authorization (commands/utils.py) and the
#     ``authorized_only`` manual-submission policy.
#
# ``authed_users`` stays deliberately FLAT — owner and admins alike land in it.
# The bot has no notion of the split and needs none: it grants no admin rights
# of its own (there is no slash command that writes this list), so the whole
# escalation surface is the web endpoints below.
# --------------------------------------------------------------------------- #
_AUTHED_USERS_KEY = "authed_users"


def _load_authed_ids(s, group_id: int):
    """Return (config_row_or_None, list[str] of Discord IDs)."""
    row = (
        s.query(GroupConfiguration)
        .filter(
            GroupConfiguration.group_id == group_id,
            GroupConfiguration.config_key == _AUTHED_USERS_KEY,
        )
        .first()
    )
    raw = None
    if row is not None:
        raw = row.config_value or getattr(row, "long_value", None)
    if not raw:
        return row, []
    try:
        data = json.loads(raw)
    except Exception:
        return row, []
    if not isinstance(data, list):
        return row, []
    return row, [str(v) for v in data if v]


def _store_authed_ids(s, group_id: int, row, ids: list[str]) -> None:
    """Persist the Discord-ID list; short lists stay in config_value so the
    bot's existing readers keep working, oversized lists spill to long_value."""
    payload = json.dumps(ids)
    if row is None:
        row = GroupConfiguration(group_id=group_id, config_key=_AUTHED_USERS_KEY)
        s.add(row)
    if len(payload) <= 255:
        row.config_value = payload
        row.long_value = None
    else:
        row.config_value = ""
        row.long_value = payload


def _authorized_entries(s, group_id: int) -> list[dict]:
    """Merged view of both stores, one entry per person."""
    grants = s.query(GroupAdmin).filter(GroupAdmin.group_id == group_id).all()
    _, authed_ids = _load_authed_ids(s, group_id)

    entries: dict[str, dict] = {}  # keyed by discord_id or "user:{id}"

    grant_users = {
        u.user_id: u
        for u in s.query(User).filter(User.user_id.in_([g.user_id for g in grants])).all()
    } if grants else {}
    for g in grants:
        u = grant_users.get(g.user_id)
        discord_id = str(u.discord_id) if (u and u.discord_id) else None
        key = discord_id or f"user:{g.user_id}"
        entries[key] = {
            "user_id": g.user_id,
            "discord_id": discord_id,
            "username": (u.username if u else None) or None,
            "role": g.role if g.role in ("owner", "admin") else "admin",
            "sources": ["web"],
        }

    if authed_ids:
        id_users = {
            str(u.discord_id): u
            for u in s.query(User).filter(User.discord_id.in_(authed_ids)).all()
        }
        for did in authed_ids:
            if did in entries:
                entries[did]["sources"].append("discord")
                continue
            u = id_users.get(did)
            entries[did] = {
                "user_id": u.user_id if u else None,
                "discord_id": did,
                "username": (u.username if u else None) or None,
                "role": "admin",
                "sources": ["discord"],
            }

    out = list(entries.values())
    out.sort(key=lambda e: (e["role"] != "owner", (e["username"] or "￿").lower()))
    return out


def _roster_payload(s, group_id: int, viewer_user_id: int, user=None) -> dict:
    """The full Roles & access view: the roster plus what the viewer may do.

    ``owner_user_id`` is grant-based and may legitimately be ``None`` — a group
    is ownerless when the migration could not identify its creator, and the UI
    turns that into a "Claim ownership" prompt. Callers must test it with
    ``is None``: user_id 0 is a real account.
    """
    return {
        "users": _authorized_entries(s, group_id),
        "owner_user_id": group_owner_user_id(s, group_id),
        "can_manage_admins": is_group_owner(s, viewer_user_id, group_id, user=user),
        "discord_perms_grant_admin": discord_perms_grant_admin(s, group_id),
        "verification_code": _code_status(s, group_id, viewer_user_id),
    }


def _code_status(s, group_id: int, viewer_user_id: int) -> dict:
    """The plugin verification code as the Roles & access tab shows it.

    Revealing or resetting is for the group's actual owner (the grant holder),
    with no superadmin bypass: staff never see a group's code. Staff withdraw
    one from /admin instead, and the owner reveals the replacement.
    """
    from db import group_verification_codes as gvc

    out = gvc.status(s, group_id)
    owner_id = group_owner_user_id(s, group_id)
    out["can_manage"] = owner_id is not None and viewer_user_id is not None and int(viewer_user_id) == owner_id
    return out


def _notify_group(s, group_id: int, content: str) -> None:
    """Announce a roster change in the group's Discord, best-effort.

    Ownership moves are exactly the kind of change a clan should not be able to
    miss, so they get posted where the members are rather than only into the
    audit log. Enqueued on the outbox — the web API never opens a gateway
    connection. Silent when the group has no drop channel configured.
    """
    try:
        from services.discord_outbox import enqueue
        from utils import group_config as gc

        channel_id = gc.get(s, group_id, gc.DROP_CHANNEL_ID)
        if not channel_id:
            return
        enqueue(s, channel_id=str(channel_id), content=content, commit=False)
    except Exception:
        # A missing channel or a wedged outbox must never fail the role change
        # the caller actually asked for.
        pass


def _mirror_admin_added(s, group_id: int, target_user, discord_id, actor_id) -> None:
    """Roles (web172a, phase 1): record a new admin as an Admin role member.

    A person added by Discord ID who has never signed in becomes a pending
    member (Discord ID only), exactly as they are bot-only on the legacy side.
    Admin covers Event manager, so a manager's separate grant is retired in
    both stores; otherwise removing them as admin later would silently hand
    the old event-manager grant back.
    """
    if target_user is not None:
        group_roles.grant_role(
            s, group_id, group_roles.ADMIN, user_id=target_user.user_id,
            discord_id=discord_id, granted_by=actor_id,
        )
        (s.query(GroupEventManager)
         .filter(GroupEventManager.group_id == group_id,
                 GroupEventManager.user_id == target_user.user_id)
         .delete(synchronize_session=False))
    elif discord_id:
        group_roles.grant_role(
            s, group_id, group_roles.ADMIN, discord_id=discord_id, granted_by=actor_id,
        )


@group_admin_bp.get("/groups/<int:group_id>/authorized-users")
async def list_authorized_users(group_id: int):
    user_id = current_user_id()

    def _load():
        with db_session() as s:
            user = load_user(s, user_id)
            # Any admin may SEE the roster — knowing who else administers your
            # group is useful and leaks nothing. Only changing it is gated.
            assert_group_permission(s, user_id, group_id, "roles.manage", manageable_guild_ids(user_id), user=user)
            return _roster_payload(s, group_id, user_id, user=user)

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


@group_admin_bp.post("/groups/<int:group_id>/authorized-users")
async def add_authorized_user(group_id: int):
    user_id = current_user_id()
    body = await json_body()
    identifier = str(body.get("identifier") or "").strip()
    if not identifier:
        abort_problem(422, "Missing identifier", "Provide a Discord ID or DropTracker username.")

    def _apply():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_owner(s, user_id, group_id, user=user)

            target_user = None
            discord_id = None
            if identifier.isdigit() and 15 <= len(identifier) <= 20:
                discord_id = identifier
                target_user = s.query(User).filter(User.discord_id == identifier).first()
            else:
                target_user = (
                    s.query(User)
                    .filter(func.lower(User.username) == identifier.lower())
                    .first()
                )
                if target_user is None:
                    abort_problem(
                        404,
                        "User not found",
                        f"No DropTracker user named '{identifier}'. "
                        "You can also add someone by their Discord ID.",
                    )
                discord_id = str(target_user.discord_id) if target_user.discord_id else None

            changed = False
            if discord_id:
                row, ids = _load_authed_ids(s, group_id)
                if discord_id not in ids:
                    ids.append(discord_id)
                    _store_authed_ids(s, group_id, row, ids)
                    changed = True
            if target_user is not None:
                existing = (
                    s.query(GroupAdmin)
                    .filter(
                        GroupAdmin.group_id == group_id,
                        GroupAdmin.user_id == target_user.user_id,
                    )
                    .first()
                )
                if existing is None:
                    s.add(GroupAdmin(
                        group_id=group_id,
                        user_id=target_user.user_id,
                        role="admin",
                        granted_by=user_id,
                    ))
                    changed = True

            if not changed:
                abort_problem(409, "Already authorized", "That user is already authorized.")
            _mirror_admin_added(s, group_id, target_user, discord_id, user_id)
            s.add(AuditLog(
                actor_user_id=user_id, group_id=group_id,
                action="group.admin.add",
                target=str(target_user.user_id) if target_user else discord_id,
                after=f"user={target_user.user_id if target_user else None} "
                      f"discord={discord_id}",
            ))
            s.commit()
            return _roster_payload(s, group_id, user_id, user=user)

    return jsonify(await asyncio.to_thread(_apply))


@group_admin_bp.delete("/groups/<int:group_id>/authorized-users")
async def remove_authorized_user(group_id: int):
    user_id = current_user_id()
    body = await json_body()
    target_user_id = body.get("user_id")
    target_discord_id = str(body.get("discord_id") or "").strip() or None
    if target_user_id is None and not target_discord_id:
        abort_problem(422, "Missing target", "Provide 'user_id' or 'discord_id'.")

    def _apply():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_owner(s, user_id, group_id, user=user)

            # Resolve the target across both stores.
            target = None
            if target_user_id is not None:
                target = s.query(User).filter(User.user_id == int(target_user_id)).first()
            elif target_discord_id:
                target = s.query(User).filter(User.discord_id == target_discord_id).first()
            discord_id = target_discord_id or (
                str(target.discord_id) if (target and target.discord_id) else None
            )

            removed = False
            grant = None
            if target is not None:
                grant = (
                    s.query(GroupAdmin)
                    .filter(
                        GroupAdmin.group_id == group_id,
                        GroupAdmin.user_id == target.user_id,
                    )
                    .first()
                )
            if grant is not None:
                # The owner is never removable, not even by themselves and not
                # even by staff: a group with no owner has nobody who can
                # appoint admins, so the only sanctioned way out of the seat is
                # to hand it to someone else first.
                if grant.role == "owner":
                    abort_problem(
                        409,
                        "Owner cannot be removed",
                        "Transfer ownership to another admin first, then remove them.",
                    )
                s.delete(grant)
                removed = True

            if discord_id:
                row, ids = _load_authed_ids(s, group_id)
                if discord_id in ids:
                    ids.remove(discord_id)
                    _store_authed_ids(s, group_id, row, ids)
                    removed = True

            if not removed:
                abort_problem(404, "Not authorized", "That user is not on the authorized list.")
            # Roles (web172a): same person, both ways they can be matched.
            group_roles.revoke_role(
                s, group_id, group_roles.ADMIN,
                user_id=target.user_id if target is not None else None,
                discord_id=discord_id,
            )
            s.add(AuditLog(
                actor_user_id=user_id, group_id=group_id,
                action="group.admin.remove",
                target=str(target.user_id) if target else discord_id,
                before=f"user={target.user_id if target else None} discord={discord_id}",
            ))
            s.commit()
            return _roster_payload(s, group_id, user_id, user=user)

    return jsonify(await asyncio.to_thread(_apply))


# --------------------------------------------------------------------------- #
# Ownership (web86a) — handover and, for groups the migration could not
# attribute, first claim.
# --------------------------------------------------------------------------- #
def _display_name(u) -> str:
    return (getattr(u, "username", None) or f"user {getattr(u, 'user_id', '?')}").strip()


@group_admin_bp.post("/groups/<int:group_id>/ownership/transfer")
async def transfer_ownership(group_id: int):
    """Hand the group to one of its existing admins.

    The outgoing owner is demoted to ``admin``, not removed — losing the group
    entirely is never what someone means by "transfer", and they stay on
    ``authed_users`` so their bot access is uninterrupted.
    """
    user_id = current_user_id()
    body = await json_body()
    target_user_id = body.get("user_id")
    if not isinstance(target_user_id, int) or isinstance(target_user_id, bool):
        abort_problem(422, "Missing target", "Provide the 'user_id' to transfer to.")

    def _apply():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_owner(s, user_id, group_id, user=user)

            owner_id = group_owner_user_id(s, group_id)
            if owner_id is None:
                abort_problem(
                    409,
                    "No owner",
                    "This group has no owner to transfer from — claim it first.",
                )
            if int(target_user_id) == owner_id:
                abort_problem(409, "Already owner", "That user already owns this group.")

            target = s.query(User).filter(User.user_id == int(target_user_id)).first()
            if target is None:
                abort_problem(404, "User not found", "No such DropTracker user.")

            # Deliberately restricted to existing admins: handing the group to
            # a stranger should take two visible steps (authorize, then
            # transfer), each of which lands in the audit log.
            target_grant = (
                s.query(GroupAdmin)
                .filter(
                    GroupAdmin.group_id == group_id,
                    GroupAdmin.user_id == int(target_user_id),
                )
                .first()
            )
            if target_grant is None:
                abort_problem(
                    409,
                    "Not an admin",
                    "Add them as an admin of this group first, then transfer.",
                )

            owner_grant = (
                s.query(GroupAdmin)
                .filter(
                    GroupAdmin.group_id == group_id,
                    GroupAdmin.user_id == owner_id,
                )
                .first()
            )
            # Demote first and flush: the uix_group_single_owner index (web86a)
            # rejects a second owner, so the seat must be vacated before it is
            # filled. Both writes are in one transaction — a failure between
            # them rolls back to the original owner rather than leaving the
            # group ownerless.
            if owner_grant is not None:
                owner_grant.role = "admin"
            s.flush()
            target_grant.role = "owner"
            s.flush()
            # Roles (web172a): the owner holds none; the outgoing owner, now
            # an admin, gets the Admin role.
            group_roles.revoke_all(
                s, group_id, user_id=target.user_id,
                discord_id=str(target.discord_id) if target.discord_id else None,
            )
            if owner_grant is not None:
                old_owner = s.query(User).filter(User.user_id == owner_id).first()
                group_roles.grant_role(
                    s, group_id, group_roles.ADMIN, user_id=owner_id,
                    discord_id=str(old_owner.discord_id) if (old_owner and old_owner.discord_id) else None,
                    granted_by=user_id,
                )

            # Both parties keep bot access; make sure the incoming owner is
            # actually on the list even if the grant predates the sync.
            if target.discord_id:
                row, ids = _load_authed_ids(s, group_id)
                if str(target.discord_id) not in ids:
                    ids.append(str(target.discord_id))
                    _store_authed_ids(s, group_id, row, ids)

            s.add(AuditLog(
                actor_user_id=user_id, group_id=group_id,
                action="group.ownership.transfer", target=str(target_user_id),
                before=f"owner={owner_id}", after=f"owner={target_user_id}",
            ))
            # The outgoing owner knows the plugin code and the incoming one does
            # not. Withdraw it so the new owner reveals their own.
            from db import group_verification_codes as gvc

            if gvc.clear_code(s, group_id, user_id, "ownership_transfer"):
                s.add(AuditLog(
                    actor_user_id=user_id, group_id=group_id,
                    action="group.verification_code.clear", target=f"group:{group_id}",
                    after="reason=ownership_transfer",
                ))
            _notify_group(
                s,
                group_id,
                f"👑 Group ownership transferred to **{_display_name(target)}**.",
            )
            s.commit()
            return _roster_payload(s, group_id, user_id, user=user)

    return jsonify(await asyncio.to_thread(_apply))


@group_admin_bp.post("/groups/<int:group_id>/ownership/claim")
async def claim_ownership(group_id: int):
    """Take ownership of a group that has none.

    29 groups came out of the web86a migration ownerless — either their creator
    could not be identified among several equal owner grants, or they never had
    a ``group_admins`` row at all. Rather than route every one of those through
    staff, any current admin may claim the seat once. Gated on
    ``assert_group_admin`` (not on a grant row) precisely because 24 of them
    have no rows at all, so their only admins are MANAGE_GUILD holders. The
    audit row and the Discord announcement are what make a bad claim visible.
    """
    user_id = current_user_id()

    def _apply():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_admin(s, user_id, group_id, manageable_guild_ids(user_id), user=user)

            if group_owner_user_id(s, group_id) is not None:
                abort_problem(
                    409,
                    "Already owned",
                    "This group already has an owner. Ask them to transfer it.",
                )

            me = s.query(User).filter(User.user_id == user_id).first()
            if me is None:
                abort_problem(404, "User not found", "Your account could not be loaded.")

            grant = (
                s.query(GroupAdmin)
                .filter(GroupAdmin.group_id == group_id, GroupAdmin.user_id == user_id)
                .first()
            )
            if grant is None:
                s.add(GroupAdmin(
                    group_id=group_id, user_id=user_id,
                    role="owner", granted_by=user_id,
                ))
            else:
                grant.role = "owner"
            # Roles (web172a): the owner holds none.
            group_roles.revoke_all(
                s, group_id, user_id=user_id,
                discord_id=str(me.discord_id) if me.discord_id else None,
            )

            if me.discord_id:
                row, ids = _load_authed_ids(s, group_id)
                if str(me.discord_id) not in ids:
                    ids.append(str(me.discord_id))
                    _store_authed_ids(s, group_id, row, ids)

            s.add(AuditLog(
                actor_user_id=user_id, group_id=group_id,
                action="group.ownership.claim", target=str(user_id),
                before="owner=None", after=f"owner={user_id}",
            ))
            _notify_group(
                s,
                group_id,
                f"👑 **{_display_name(me)}** claimed ownership of this group on "
                "DropTracker. If that wasn't expected, contact support.",
            )
            try:
                s.commit()
            except IntegrityError:
                # Two admins clicked "claim" at the same time. uix_group_single_owner
                # let exactly one through; tell the loser what happened rather
                # than handing them a 500.
                s.rollback()
                abort_problem(
                    409,
                    "Already owned",
                    "Somebody else just claimed this group. Reload to see who.",
                )
            return _roster_payload(s, group_id, user_id, user=user)

    return jsonify(await asyncio.to_thread(_apply))


# --------------------------------------------------------------------------- #
# Plugin verification code (web141a) — the second factor for administering the
# group from the RuneLite plugin. Shown once; see db/group_verification_codes.
# --------------------------------------------------------------------------- #
def _assert_code_owner(s, user_id: int, group_id: int) -> None:
    owner_id = group_owner_user_id(s, group_id)
    if owner_id is None:
        abort_problem(
            409,
            "No owner",
            "This group has no owner yet. Claim ownership first, then reveal the code.",
            extra={"code": "group_ownerless"},
        )
    if user_id is None or int(user_id) != owner_id:
        abort_problem(
            403,
            "Owner only",
            "Only this group's owner can reveal or reset its verification code.",
            extra={"code": "group_owner_required"},
        )


def _issue_code_response(group_id: int, via: str):
    """Shared body of reveal and reset: they differ only in the state they need."""
    user_id = current_user_id()

    def _apply():
        from db import group_verification_codes as gvc

        with db_session() as s:
            user = load_user(s, user_id)
            _assert_code_owner(s, user_id, group_id)
            row = gvc.get_row(s, group_id, for_update=True)
            active = bool(row and row.code_hash)
            if via == "reveal" and active:
                abort_problem(
                    409,
                    "Already revealed",
                    "This group's code has already been shown. Reset it to get a new one.",
                    extra={"code": "code_already_revealed"},
                )
            if via == "reset" and not active:
                abort_problem(
                    409,
                    "No code to reset",
                    "This group has no active code. Reveal one instead.",
                    extra={"code": "code_not_active"},
                )
            try:
                code = gvc.issue_code(s, group_id, user_id, via, row=row)
            except gvc.CodeKeyMissing:
                abort_problem(503, "Unavailable", "Verification codes are not configured on this server.")
            except IntegrityError:
                # Two first reveals raced to insert the row; the other one won
                # and its owner has the code.
                s.rollback()
                abort_problem(
                    409,
                    "Already revealed",
                    "This group's code was just revealed. Reset it to get a new one.",
                    extra={"code": "code_already_revealed"},
                )
            s.add(AuditLog(
                actor_user_id=user_id, group_id=group_id,
                action=f"group.verification_code.{via}", target=f"group:{group_id}",
            ))
            if via == "reset":
                _notify_group(
                    s,
                    group_id,
                    f"🔑 **{_display_name(user)}** reset this group's DropTracker plugin "
                    "verification code. Anyone using the old code has been signed out.",
                )
            s.commit()
            payload = _roster_payload(s, group_id, user_id, user=user)
            payload["code"] = code
            return payload

    return _apply


@group_admin_bp.post("/groups/<int:group_id>/verification-code/reveal")
async def reveal_verification_code(group_id: int):
    """Owner only, once: create the group's code and show it.

    Groups get no code until their owner asks for one, so nothing sits in the
    database waiting to be read. After this the code cannot be seen again.
    """
    payload = await asyncio.to_thread(_issue_code_response(group_id, "reveal"))
    return private_no_store(jsonify(payload))


@group_admin_bp.post("/groups/<int:group_id>/verification-code/reset")
async def reset_verification_code(group_id: int):
    """Owner only: replace the active code with a new one and show it once.

    The old code stops working at once, and so does every plugin session minted
    from it (they are bound to the code's generation).
    """
    payload = await asyncio.to_thread(_issue_code_response(group_id, "reset"))
    return private_no_store(jsonify(payload))


@group_admin_bp.patch("/groups/<int:group_id>/admin-policy")
async def set_admin_policy(group_id: int):
    """Owner-only switch: does Discord MANAGE_GUILD still grant site admin?

    Lives here rather than in ``config_registry`` on purpose — PATCH
    /groups/{id}/config is open to every admin and rejects unregistered keys
    (422), so registering this one would hand admins the very lever that
    decides who counts as an admin.
    """
    user_id = current_user_id()
    body = await json_body()
    value = body.get("discord_perms_grant_admin")
    if not isinstance(value, bool):
        abort_problem(
            422, "Invalid value", "'discord_perms_grant_admin' must be true or false."
        )

    def _apply():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_owner(s, user_id, group_id, user=user)

            before = discord_perms_grant_admin(s, group_id)
            row = (
                s.query(GroupConfiguration)
                .filter(
                    GroupConfiguration.group_id == group_id,
                    GroupConfiguration.config_key == DISCORD_ADMIN_POLICY_KEY,
                )
                .first()
            )
            stored = "true" if value else "false"
            if row is None:
                s.add(GroupConfiguration(
                    group_id=group_id,
                    config_key=DISCORD_ADMIN_POLICY_KEY,
                    config_value=stored,
                ))
            else:
                row.config_value = stored

            s.add(AuditLog(
                actor_user_id=user_id, group_id=group_id,
                action="group.admin_policy.update",
                target=f"group_configurations.{DISCORD_ADMIN_POLICY_KEY}",
                before=str(before), after=stored,
            ))
            s.commit()

            # resolve_group_role reads this through group_config's 30s in-process
            # TTL cache. Dropping it here makes the change immediate for THIS
            # hypercorn worker; the other one (webapi runs --workers 2) keeps its
            # own copy for up to 30s. Bounded and acceptable for a policy flip —
            # but it does mean "turn it off" is not instantly airtight.
            from utils import group_config as gc
            gc.invalidate(group_id, DISCORD_ADMIN_POLICY_KEY)

            return _roster_payload(s, group_id, user_id, user=user)

    return jsonify(await asyncio.to_thread(_apply))


# --------------------------------------------------------------------------- #
# Event managers (web64a) — members trusted to fully manage the group's EVENTS
# without any group-admin access. Web-only (no authed_users / Discord sync).
# Only real group admins may grant/revoke the role (assert_group_admin), so an
# event manager can never appoint another. The grant is keyed on a DropTracker
# user id, so the target must have signed in at least once.
# --------------------------------------------------------------------------- #
def _event_manager_entries(s, group_id: int) -> list[dict]:
    rows = (s.query(GroupEventManager)
            .filter(GroupEventManager.group_id == group_id).all())
    if not rows:
        return []
    users = {
        u.user_id: u for u in s.query(User)
        .filter(User.user_id.in_([r.user_id for r in rows])).all()
    }
    out = []
    for r in rows:
        u = users.get(r.user_id)
        out.append({
            "user_id": r.user_id,
            "discord_id": str(u.discord_id) if (u and u.discord_id) else None,
            "username": (u.username if u else None),
        })
    out.sort(key=lambda e: (e["username"] or "￿").lower())
    return out


@group_admin_bp.get("/groups/<int:group_id>/event-managers")
async def list_event_managers(group_id: int):
    user_id = current_user_id()

    def _load():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_permission(s, user_id, group_id, "roles.manage", manageable_guild_ids(user_id), user=user)
            return {"managers": _event_manager_entries(s, group_id)}

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


@group_admin_bp.post("/groups/<int:group_id>/event-managers")
async def add_event_manager(group_id: int):
    user_id = current_user_id()
    body = await json_body()
    identifier = str(body.get("identifier") or "").strip()
    if not identifier:
        abort_problem(422, "Missing identifier", "Provide a Discord ID or DropTracker username.")

    def _apply():
        with db_session() as s:
            user = load_user(s, user_id)
            guild_ids = manageable_guild_ids(user_id)
            assert_group_permission(s, user_id, group_id, "roles.manage", guild_ids, user=user)
            em_role = group_roles.ensure_system_roles(s, group_id)[group_roles.EVENT_MANAGER]
            assert_can_assign_role(s, user_id, group_id, group_roles.role_permissions(em_role),
                                   guild_ids, user=user)

            # Web-only role → the target must be an existing DropTracker user.
            if identifier.isdigit() and 15 <= len(identifier) <= 20:
                target_user = s.query(User).filter(User.discord_id == identifier).first()
                if target_user is None:
                    abort_problem(
                        404, "User not found",
                        "No DropTracker user with that Discord ID has signed in "
                        "yet — they must sign in to the website once before they "
                        "can be made an event manager.")
            else:
                target_user = (s.query(User)
                               .filter(func.lower(User.username) == identifier.lower())
                               .first())
                if target_user is None:
                    abort_problem(
                        404, "User not found",
                        f"No DropTracker user named '{identifier}'. You can also "
                        "add someone by their Discord ID.")

            # A full admin already manages events — no separate grant needed.
            if (s.query(GroupAdmin)
                    .filter(GroupAdmin.group_id == group_id,
                            GroupAdmin.user_id == target_user.user_id).first()):
                abort_problem(409, "Already an admin",
                              "That user already administers this group and can "
                              "manage events.")
            if (s.query(GroupEventManager)
                    .filter(GroupEventManager.group_id == group_id,
                            GroupEventManager.user_id == target_user.user_id).first()):
                abort_problem(409, "Already a manager",
                              "That user is already an event manager.")

            s.add(GroupEventManager(group_id=group_id, user_id=target_user.user_id,
                                    granted_by=user_id))
            group_roles.grant_role(
                s, group_id, group_roles.EVENT_MANAGER, user_id=target_user.user_id,
                discord_id=str(target_user.discord_id) if target_user.discord_id else None,
                granted_by=user_id,
            )
            s.add(AuditLog(
                actor_user_id=user_id, group_id=group_id,
                action="group.event_manager.add", target=str(target_user.user_id),
                after=f"user={target_user.user_id}",
            ))
            s.commit()
            return {"managers": _event_manager_entries(s, group_id)}

    return jsonify(await asyncio.to_thread(_apply))


@group_admin_bp.delete("/groups/<int:group_id>/event-managers")
async def remove_event_manager(group_id: int):
    user_id = current_user_id()
    body = await json_body()
    target_user_id = body.get("user_id")
    if not isinstance(target_user_id, int) or isinstance(target_user_id, bool):
        abort_problem(422, "Missing target", "Provide 'user_id'.")

    def _apply():
        with db_session() as s:
            user = load_user(s, user_id)
            guild_ids = manageable_guild_ids(user_id)
            assert_group_permission(s, user_id, group_id, "roles.manage", guild_ids, user=user)
            em_role = group_roles.ensure_system_roles(s, group_id)[group_roles.EVENT_MANAGER]
            assert_can_assign_role(s, user_id, group_id, group_roles.role_permissions(em_role),
                                   guild_ids, user=user)
            grant = (s.query(GroupEventManager)
                     .filter(GroupEventManager.group_id == group_id,
                             GroupEventManager.user_id == int(target_user_id)).first())
            if grant is None:
                abort_problem(404, "Not a manager",
                              "That user is not an event manager of this group.")
            s.delete(grant)
            group_roles.revoke_role(s, group_id, group_roles.EVENT_MANAGER,
                                    user_id=int(target_user_id))
            s.add(AuditLog(
                actor_user_id=user_id, group_id=group_id,
                action="group.event_manager.remove", target=str(target_user_id),
                after=f"user={target_user_id}",
            ))
            s.commit()
            return {"managers": _event_manager_entries(s, group_id)}

    return jsonify(await asyncio.to_thread(_apply))


# --------------------------------------------------------------------------- #
# Members + hidden players
# --------------------------------------------------------------------------- #
# Members page (ticket 521): who has linked a Discord account and who runs the
# plugin. Plugin sightings (player_plugin_versions) start on 2026-10-04; an
# account that only submitted before then reads "inactive" with no last-seen.
_MEMBER_PLUGIN_ACTIVE_DAYS = 30
MEMBER_STATUS_FILTERS = ("linked", "not_linked", "not_in_discord",
                         "plugin", "plugin_active", "no_plugin")


def _member_plugin_state(s, roster_ids) -> tuple[dict, set]:
    """Per player: the latest plugin sighting, and who ever had drops tracked.

    Returns ``({player_id: (last_seen, version)}, {player_id, ...})``. The
    sightings table only exists since 2026-10-04, so an account that tracked
    drops before then and has not submitted since is in the second set only.
    """
    if not roster_ids:
        return {}, set()
    seen = {}
    for pid, version, last_seen in s.execute(
        text(
            "SELECT player_id, version, last_seen FROM player_plugin_versions "
            "WHERE player_id IN :pids"
        ).bindparams(bindparam("pids", expanding=True)),
        {"pids": roster_ids},
    ).fetchall():
        if pid not in seen or last_seen > seen[pid][0]:
            seen[pid] = (last_seen, version)
    # Same loose index scan as the Diagnostics "tracked ever" count.
    tracked = {
        pid for (pid,) in s.execute(
            text(
                "SELECT DISTINCT player_id FROM player_npc_hourly_totals "
                "WHERE player_id IN :pids"
            ).bindparams(bindparam("pids", expanding=True)),
            {"pids": roster_ids},
        ).fetchall()
    }
    return seen, tracked


def member_plugin_status(last_seen, tracked: bool, now: datetime) -> str:
    """'active' (seen in the last 30 days), 'inactive' (used it before) or 'never'."""
    if last_seen is not None and now - last_seen <= timedelta(days=_MEMBER_PLUGIN_ACTIVE_DAYS):
        return "active"
    if last_seen is not None or tracked:
        return "inactive"
    return "never"


def _absent_discord_ids(s, group_id: int):
    """Linked Discord ids the rank role sync found outside the clan's server,
    or None when it isn't running here: the web API can't ask Discord itself."""
    from services import rank_roles as rr

    return rr.absent_ids(group_id, rr.load_config_row(s, group_id))


def member_matches_status(member: dict, status: str) -> bool:
    if status == "linked":
        return member["discord_linked"]
    if status == "not_linked":
        return not member["discord_linked"]
    if status == "not_in_discord":
        return bool(member.get("not_in_discord"))
    if status == "plugin":
        return member["plugin"] != "never"
    if status == "plugin_active":
        return member["plugin"] == "active"
    if status == "no_plugin":
        return member["plugin"] == "never"
    return True


@group_admin_bp.get("/groups/<int:group_id>/members")
async def group_members(group_id: int):
    user_id = current_user_id()
    page, limit = parse_page(request)
    q = (request.args.get("q") or "").strip().lower()
    status = (request.args.get("status") or "").strip().lower()
    if status not in MEMBER_STATUS_FILTERS:
        status = ""

    def _load():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_permission(s, user_id, group_id, "members.view", manageable_guild_ids(user_id), user=user)

            group = s.query(Group).filter(Group.group_id == group_id).first()
            if not group:
                abort_problem(404, "Group not found", f"No group with id {group_id}.")

            hidden_ids = {
                pid for (pid,) in s.query(IgnoredPlayer.player_id)
                .filter(IgnoredPlayer.group_id == group_id).all()
            }
            partition = period_to_partition("all")
            # Linked = the account is claimed by a DropTracker user, and every
            # user signs in with Discord. user_id 0 is a real user: test the
            # joined row, never the id's truthiness.
            rows = (
                s.query(Player.player_id, Player.player_name, User.user_id, User.discord_id)
                .join(Player.groups)
                .outerjoin(User, User.user_id == Player.user_id)
                .filter(Group.group_id == group_id)
                .all()
            )
            seen, tracked = _member_plugin_state(s, [row[0] for row in rows])
            absent = _absent_discord_ids(s, group_id)
            now = datetime.now()

            members = []
            for pid, name, linked_user, discord_id in rows:
                last_seen, version = seen.get(pid, (None, None))
                members.append({
                    "id": pid,
                    "name": name,
                    "hidden": pid in hidden_ids,
                    "discord_linked": linked_user is not None,
                    "not_in_discord": bool(absent) and str(discord_id or "") in absent,
                    "plugin": member_plugin_status(last_seen, pid in tracked, now),
                    "plugin_last_seen_ts": int(last_seen.timestamp()) if last_seen else None,
                    "plugin_version": version,
                })
            summary = {
                "total": len(members),
                "discord_linked": sum(m["discord_linked"] for m in members),
                # None = unknown (no rank role sync), so the site hides the filter.
                "not_in_discord": (None if absent is None
                                   else sum(m["not_in_discord"] for m in members)),
                "plugin": sum(m["plugin"] != "never" for m in members),
                "plugin_active": sum(m["plugin"] == "active" for m in members),
                "linked_and_plugin": sum(
                    m["discord_linked"] and m["plugin"] != "never" for m in members
                ),
            }
            members = [
                m for m in members
                if (not q or rsn_contains(m["name"] or "", q))
                and (not status or member_matches_status(m, status))
            ]
            # Loot is read from Redis only for the rows that survive the filters.
            for m in members:
                m["total_loot"] = money(player_month_total(m["id"], partition))
            members.sort(key=lambda m: m["total_loot"]["value"], reverse=True)
            total = len(members)
            start = (page - 1) * limit
            return {
                "members": members[start:start + limit],
                "summary": summary,
                "meta": {"page": page, "limit": limit, "total": total},
            }

    payload = await asyncio.to_thread(_load)
    return private_no_store(jsonify(payload))


@group_admin_bp.get("/groups/<int:group_id>/hidden-players")
async def get_hidden_players(group_id: int):
    user_id = current_user_id()

    def _load():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_permission(s, user_id, group_id, "members.view", manageable_guild_ids(user_id), user=user)
            ids = [pid for (pid,) in s.query(IgnoredPlayer.player_id)
                   .filter(IgnoredPlayer.group_id == group_id).all()]
            return {"hidden_player_ids": ids}

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


@group_admin_bp.patch("/groups/<int:group_id>/hidden-players")
async def set_hidden_player(group_id: int):
    user_id = current_user_id()
    body = await json_body()
    player_id = body.get("player_id")
    hidden = body.get("hidden")
    if not isinstance(player_id, int) or not isinstance(hidden, bool):
        abort_problem(422, "Invalid body", "'player_id' (int) and 'hidden' (bool) required.")

    def _apply():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_permission(s, user_id, group_id, "members.manage", manageable_guild_ids(user_id), user=user)
            existing = (
                s.query(IgnoredPlayer)
                .filter(IgnoredPlayer.group_id == group_id, IgnoredPlayer.player_id == player_id)
                .first()
            )
            if hidden and not existing:
                s.add(IgnoredPlayer(group_id=group_id, player_id=player_id))
            elif not hidden and existing:
                s.delete(existing)
            s.commit()

    await asyncio.to_thread(_apply)
    return jsonify({"ok": True})


# --------------------------------------------------------------------------- #
# WOM sync
# --------------------------------------------------------------------------- #
@group_admin_bp.post("/groups/<int:group_id>/wom-sync")
async def wom_sync(group_id: int):
    user_id = current_user_id()

    def _authorize():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_permission(s, user_id, group_id, "members.manage", manageable_guild_ids(user_id), user=user)
            group = s.query(Group).filter(Group.group_id == group_id).first()
            if not group:
                abort_problem(404, "Group not found", f"No group with id {group_id}.")
            if not group.wom_id:
                abort_problem(400, "No WOM id", "This group has no WOM id configured.")
            return int(group.wom_id)

    wom_id = await asyncio.to_thread(_authorize)

    try:
        from db.ops import sync_group_from_wom_with_stats

        result = await sync_group_from_wom_with_stats(wom_id=wom_id)
    except Exception as e:
        abort_problem(502, "WOM sync failed", str(e))

    # ``added``/``removed`` come back as lists of player names, not counts.
    return jsonify({
        "added": len(result.get("added") or []),
        "removed": len(result.get("removed") or []),
        "total": int(result.get("total_members") or 0),
        "synced_ts": int(time.time()),
        # A cooldown is a real outcome, not a sync that changed nothing: without
        # these the UI rendered "+0 / -0" and the admin re-clicked forever,
        # never learning the request had not reached WOM at all (§15 — still no
        # error status; the caller decides how to present it).
        "on_cooldown": bool(result.get("on_cooldown")),
        "cooldown_remaining_seconds": int(result.get("cooldown_remaining_seconds") or 0),
        "skipped_removals": bool(result.get("skipped_removals")),
    })


# --------------------------------------------------------------------------- #
# Diagnostics
#
# Two different questions share this panel, and conflating them is what made the
# original version useless:
#
#   1. "Is the pipeline working?" — heartbeats, warnings, last-seen per kind.
#   2. "Is my clan actually using it?" — volume, coverage, when people play.
#
# (2) cannot be answered from `notified`: that table only ever gets a row when a
# submission clears the group's announce threshold AND lands in Discord, and it
# only records drops at all (clog/pb/ca notifications never insert). For Renatus
# in Sept 2026 that is ~7 rows/day against ~20,000 tracked drops — the old chart
# was plotting the announcement rate and calling it "Submissions".
#
# Volume therefore comes from `player_npc_hourly_totals`, the hourly rollup the
# player-totals service already maintains (services/npc_totals.py). Measured on
# prod: a 502-member roster over 90 days answers in ~0.2s from the rollup versus
# ~7s for the equivalent scan of `drops` (215M rows) — same numbers, verified
# day-by-day. The rollup's `date_hour` also hands us the hour-of-day breakdown
# for free, which a `drops` scan would have to pay for again.
# --------------------------------------------------------------------------- #
DIAG_RANGE_DAYS = (7, 30, 90)
_DIAG_CACHE_TTL = 120  # a heartbeat panel; two minutes stale is invisible
_DIAG_TOP_LIMIT = 8
# Every volume query is an `IN (roster)` range scan, so cost scales with the
# roster. Real clans top out around 500 members (~1.3s for 90 days); group 2 is
# the infrastructure pseudo-group holding all ~24,000 tracked players and takes
# ~20s, which would pin a hypercorn worker against the engine's 30s read
# timeout. Superadmins can open any group's panel, so the guard is on the size
# rather than on the two known infrastructure ids.
_DIAG_MAX_ROSTER = 2000

# Non-drop submission kinds, in the order the panel lists them. Each is a small
# table (<350k rows) indexed on (player_id) and (date_added), so the whole set
# costs well under a second for a roster of any realistic size.
_DIAG_SUBMISSION_KINDS = (
    ("clogs", "Collection log", "collection"),
    ("pbs", "Personal bests", "personal_best"),
    ("cas", "Combat achievements", "combat_achievement"),
    ("pets", "Pets", "player_pets"),
    ("deaths", "Deaths", "player_deaths"),
    ("quests", "Quests", "quest_completions"),
)


def _diag_hour_key(day) -> str:
    """`date_hour` is stored as `YYYY-MM-DD-HH` (services/npc_totals.py), so the
    window bound has to be built in that shape — an ISO datetime string would
    still compare, but against the wrong boundary."""
    return day.strftime("%Y-%m-%d-00")


@group_admin_bp.get("/groups/<int:group_id>/diagnostics")
async def diagnostics(group_id: int):
    user_id = current_user_id()
    try:
        range_days = int(request.args.get("days", 30))
    except (TypeError, ValueError):
        range_days = 30
    if range_days not in DIAG_RANGE_DAYS:
        range_days = 30

    def _load():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_permission(s, user_id, group_id, "diagnostics.view", manageable_guild_ids(user_id), user=user)

            group = s.query(Group).filter(Group.group_id == group_id).first()
            if not group:
                abort_problem(404, "Group not found", f"No group with id {group_id}.")

            cached = _diag_cache_get(group_id, range_days)
            if cached is not None:
                payload = cached
            else:
                payload = _build_diagnostics(s, group, range_days)
                _diag_cache_set(group_id, range_days, payload)
            # Read live, never cached: once an admin fixes a thread the next
            # bot pass clears the record, and the panel should agree at once.
            return {**payload, "channel_problems": _diag_channel_problems(group_id)}

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


def _diag_channel_problems(group_id: int) -> list:
    """Boards the bot could not update because their thread is archived and
    it may not reopen it (utils/discord_threads records these per pass)."""
    try:
        from utils.discord_threads import group_thread_health

        return [r for r in group_thread_health(group_id) if r.get("problem")]
    except Exception:
        return []


def _diag_cache_key(group_id: int, range_days: int) -> str:
    return f"groupdiag:{group_id}:{range_days}"


def _diag_cache_get(group_id: int, range_days: int):
    conn = _rc()
    if conn is None:
        return None
    try:
        raw = conn.get(_diag_cache_key(group_id, range_days))
        return json.loads(raw) if raw else None
    except Exception:
        return None


def _diag_cache_set(group_id: int, range_days: int, payload: dict) -> None:
    conn = _rc()
    if conn is None:
        return
    try:
        conn.setex(
            _diag_cache_key(group_id, range_days),
            _DIAG_CACHE_TTL,
            json.dumps(payload, separators=(",", ":")),
        )
    except Exception:
        pass


def _build_diagnostics(s, group, range_days: int) -> dict:
    group_id = int(group.group_id)
    now = datetime.now()
    today = now.date()
    window_start_day = today - timedelta(days=range_days - 1)
    window_start = datetime(window_start_day.year, window_start_day.month, window_start_day.day)
    # The comparison window is the same length immediately before this one, so
    # the deltas answer "up or down versus the last N days", not "versus a
    # partial period" — the trap that makes a 30-day panel look like a crash
    # every time it is opened early in a month.
    prev_start_day = window_start_day - timedelta(days=range_days)
    prev_start = datetime(prev_start_day.year, prev_start_day.month, prev_start_day.day)

    roster_ids = [
        int(r[0])
        for r in s.execute(
            text(
                "SELECT DISTINCT player_id FROM user_group_association "
                "WHERE group_id = :gid AND player_id IS NOT NULL"
            ),
            {"gid": group_id},
        ).fetchall()
        if r[0]
    ]
    roster_size = len(roster_ids)
    oversized = roster_size > _DIAG_MAX_ROSTER
    if oversized:
        # Empty roster => every helper below short-circuits to zeros, and the
        # `oversized` flag tells the panel to say so instead of reporting a dead
        # clan.
        roster_ids = []

    try:
        from web_api.common import hidden_player_ids

        hidden_ids = set(hidden_player_ids()) & set(roster_ids)
    except Exception:
        hidden_ids = set()

    ignored_ids = {
        int(r[0])
        for r in s.execute(
            text("SELECT player_id FROM ignored_players WHERE group_id = :gid"),
            {"gid": group_id},
        ).fetchall()
        if r[0]
    }

    daily = _diag_daily(s, roster_ids, window_start_day, range_days)
    announcements = _diag_announcements(s, group_id, window_start, range_days)
    for row in daily:
        row["announcements"] = announcements.get(row["date"], 0)

    hour_matrix = _diag_hour_matrix(s, roster_ids, window_start_day)
    coverage = _diag_coverage(s, roster_ids, today, window_start_day)
    coverage["roster"] = roster_size
    kinds = _diag_submission_kinds(s, roster_ids, window_start)
    top_players = _diag_top_players(s, roster_ids, hidden_ids, window_start_day)
    top_npcs = _diag_top_npcs(s, roster_ids, window_start_day)
    prev = _diag_window_totals(s, roster_ids, prev_start_day, range_days)

    last_tracked_ts = _diag_last_tracked(s, roster_ids)
    if oversized:
        # Nothing roster-scoped was measured, so fall back to the site-wide
        # heartbeat rather than rendering "Intake: Down" for a group whose
        # activity we deliberately declined to compute.
        site_last = s.execute(text("SELECT MAX(date_added) FROM drops")).scalar()
        last_tracked_ts = int(site_last.timestamp()) if site_last else None
    last_announced = (
        s.query(NotifiedSubmission.date_added)
        .filter(NotifiedSubmission.group_id == group_id)
        .order_by(NotifiedSubmission.date_added.desc())
        .first()
    )
    last_announced_ts = (
        int(last_announced[0].timestamp()) if last_announced and last_announced[0] else None
    )

    totals = {
        "drops": sum(r["drops"] for r in daily),
        "gp": sum(r["gp"] for r in daily),
        "announcements": sum(r["announcements"] for r in daily),
        "active_players": coverage["active_window"],
    }

    return {
        # --- Original contract (unchanged shape; the frontend still reads it) --
        # `intake_healthy` used to be MAX(date_added) over the whole `drops`
        # table, so it read "Healthy" on a group that had not submitted anything
        # in a year — it was measuring the site, not the clan. It is this
        # group's own heartbeat now.
        "intake_healthy": bool(
            last_tracked_ts and (int(now.timestamp()) - last_tracked_ts) < 24 * 3600
        ),
        "last_submission_ts": last_tracked_ts,
        "members_synced_ts": _diag_members_synced_ts(s, group),
        "activity_7d": [
            {"date": r["date"], "submissions": r["announcements"]} for r in daily[-7:]
        ],
        "warnings": _diag_warnings(s, group, coverage, last_tracked_ts, oversized),
        # --- Added by web111a ------------------------------------------------
        "range_days": range_days,
        "generated_ts": int(now.timestamp()),
        "last_announcement_ts": last_announced_ts,
        "totals": totals,
        "previous_totals": prev,
        "daily": daily,
        "hour_matrix": hour_matrix,
        "oversized": oversized,
        "coverage": {
            "roster": roster_size,
            "active_7d": coverage["active_7d"],
            "active_30d": coverage["active_30d"],
            "active_window": coverage["active_window"],
            "tracked_ever": coverage["tracked_ever"],
            "hidden": len(hidden_ids),
            "ignored": len(ignored_ids),
        },
        "kinds": kinds,
        "top_players": top_players,
        "top_npcs": top_npcs,
    }


def _diag_daily(s, roster_ids, start_day, range_days) -> list:
    """Tracked drops/gp/active players per UTC day, zero-filled across the whole
    window so the chart keeps its x-axis on a quiet day instead of silently
    compressing to the days that happen to have data."""
    days = [(start_day + timedelta(days=i)).isoformat() for i in range(range_days)]
    buckets = {d: {"date": d, "drops": 0, "gp": 0, "players": 0} for d in days}
    if not roster_ids:
        return [buckets[d] for d in days]

    rows = s.execute(
        text(
            "SELECT SUBSTRING(date_hour, 1, 10) AS d, "
            "       SUM(drop_count) AS drops, "
            "       SUM(total_value) AS gp, "
            "       COUNT(DISTINCT player_id) AS players "
            "FROM player_npc_hourly_totals "
            "WHERE player_id IN :pids AND date_hour >= :since "
            "GROUP BY d"
        ).bindparams(bindparam("pids", expanding=True)),
        {"pids": roster_ids, "since": _diag_hour_key(start_day)},
    ).fetchall()
    for day, drops, gp, players in rows:
        bucket = buckets.get(str(day))
        if bucket is not None:
            bucket["drops"] = int(drops or 0)
            bucket["gp"] = int(gp or 0)
            bucket["players"] = int(players or 0)
    return [buckets[d] for d in days]


def _diag_announcements(s, group_id: int, window_start, range_days) -> dict:
    """Discord posts per day for the same window — the *output* side of the
    pipeline. Kept next to the tracked volume because the gap between the two
    lines is exactly what an admin asking "why isn't this posting?" needs."""
    rows = s.execute(
        text(
            "SELECT DATE(date_added) AS d, COUNT(*) AS n FROM notified "
            "WHERE group_id = :gid AND date_added >= :since GROUP BY d"
        ),
        {"gid": group_id, "since": window_start},
    ).fetchall()
    return {str(d): int(n or 0) for d, n in rows}


def _diag_hour_matrix(s, roster_ids, start_day) -> list:
    """7x24 drop counts, `[weekday][hour]`, weekday 0 = Monday, hours UTC.

    Returned as a matrix rather than a pre-rendered "most active time" because
    the viewer's clock is the one that matters: the client rotates this by its
    own UTC offset. That rotation is exact for whole-hour offsets and off by an
    hour across a DST boundary inside the window, which a heatmap can absorb.
    """
    matrix = [[0] * 24 for _ in range(7)]
    if not roster_ids:
        return matrix
    rows = s.execute(
        text(
            "SELECT WEEKDAY(SUBSTRING(date_hour, 1, 10)) AS dow, "
            "       CAST(SUBSTRING(date_hour, 12, 2) AS UNSIGNED) AS hr, "
            "       SUM(drop_count) AS drops "
            "FROM player_npc_hourly_totals "
            "WHERE player_id IN :pids AND date_hour >= :since "
            "GROUP BY dow, hr"
        ).bindparams(bindparam("pids", expanding=True)),
        {"pids": roster_ids, "since": _diag_hour_key(start_day)},
    ).fetchall()
    for dow, hr, drops in rows:
        if dow is None or hr is None:
            continue
        d, h = int(dow), int(hr)
        if 0 <= d < 7 and 0 <= h < 24:
            matrix[d][h] = int(drops or 0)
    return matrix


def _diag_coverage(s, roster_ids, today, window_start_day) -> dict:
    """How much of the roster the plugin actually reaches.

    This is the number most clan admins are really after: a 400-name WOM roster
    with 80 people submitting is not a broken pipeline, it is an install
    problem, and nothing on the old panel could tell those two apart.
    """
    out = {
        "roster": len(roster_ids),
        "active_7d": 0,
        "active_30d": 0,
        "active_window": 0,
        "tracked_ever": 0,
    }
    if not roster_ids:
        return out

    def _distinct_since(day):
        return int(
            s.execute(
                text(
                    "SELECT COUNT(DISTINCT player_id) FROM player_npc_hourly_totals "
                    "WHERE player_id IN :pids AND date_hour >= :since"
                ).bindparams(bindparam("pids", expanding=True)),
                {"pids": roster_ids, "since": _diag_hour_key(day)},
            ).scalar()
            or 0
        )

    out["active_7d"] = _distinct_since(today - timedelta(days=6))
    out["active_30d"] = _distinct_since(today - timedelta(days=29))
    out["active_window"] = (
        out["active_7d"]
        if window_start_day == today - timedelta(days=6)
        else out["active_30d"]
        if window_start_day == today - timedelta(days=29)
        else _distinct_since(window_start_day)
    )
    # "Ever" is bounded by the rollup's own horizon (it starts 2024-10), which is
    # older than the plugin adoption this number is about. Unbounded on purpose:
    # the (player_id, ...) index turns it into a loose index scan, ~30ms for a
    # 500-name roster, so there is nothing to gain from a date floor.
    out["tracked_ever"] = int(
        s.execute(
            text(
                "SELECT COUNT(DISTINCT player_id) FROM player_npc_hourly_totals "
                "WHERE player_id IN :pids"
            ).bindparams(bindparam("pids", expanding=True)),
            {"pids": roster_ids},
        ).scalar()
        or 0
    )
    return out


def _diag_window_totals(s, roster_ids, start_day, range_days) -> dict:
    """Totals for an arbitrary window — used for the preceding period, so the
    headline numbers can carry a trend instead of a bare count."""
    out = {"drops": 0, "gp": 0, "active_players": 0}
    if not roster_ids:
        return out
    end_day = start_day + timedelta(days=range_days)
    row = s.execute(
        text(
            "SELECT SUM(drop_count), SUM(total_value), COUNT(DISTINCT player_id) "
            "FROM player_npc_hourly_totals "
            "WHERE player_id IN :pids AND date_hour >= :since AND date_hour < :until"
        ).bindparams(bindparam("pids", expanding=True)),
        {
            "pids": roster_ids,
            "since": _diag_hour_key(start_day),
            "until": _diag_hour_key(end_day),
        },
    ).first()
    if row:
        out["drops"] = int(row[0] or 0)
        out["gp"] = int(row[1] or 0)
        out["active_players"] = int(row[2] or 0)
    return out


def _diag_submission_kinds(s, roster_ids, window_start) -> list:
    """Per-kind counts + last-seen. `notified` cannot answer this — it only ever
    stores drop rows (clog/pb/ca notifications insert nothing), so a clan whose
    collection-log posts had stopped looked identical to one whose members had
    simply not logged a slot."""
    out = [{"key": "drops", "label": "Drops", "count": 0, "last_ts": None}]
    if not roster_ids:
        return out + [
            {"key": k, "label": label, "count": 0, "last_ts": None}
            for k, label, _ in _DIAG_SUBMISSION_KINDS
        ]

    drop_row = s.execute(
        text(
            "SELECT SUM(drop_count), MAX(last_drop_time) FROM player_npc_hourly_totals "
            "WHERE player_id IN :pids AND date_hour >= :since"
        ).bindparams(bindparam("pids", expanding=True)),
        {"pids": roster_ids, "since": _diag_hour_key(window_start.date())},
    ).first()
    if drop_row:
        out[0]["count"] = int(drop_row[0] or 0)
        out[0]["last_ts"] = int(drop_row[1].timestamp()) if drop_row[1] else None

    for key, label, table in _DIAG_SUBMISSION_KINDS:
        row = s.execute(
            text(
                f"SELECT COUNT(*), MAX(date_added) FROM {table} "  # noqa: S608 - table names are a literal tuple above
                "WHERE player_id IN :pids AND date_added >= :since"
            ).bindparams(bindparam("pids", expanding=True)),
            {"pids": roster_ids, "since": window_start},
        ).first()
        out.append(
            {
                "key": key,
                "label": label,
                "count": int(row[0] or 0) if row else 0,
                "last_ts": int(row[1].timestamp()) if row and row[1] else None,
            }
        )
    return out


def _diag_top_players(s, roster_ids, hidden_ids, start_day) -> list:
    """Named, so it excludes players who opted out of public display — the
    aggregate panels above still count their loot, this list just doesn't name
    them."""
    visible = [pid for pid in roster_ids if pid not in hidden_ids]
    if not visible:
        return []
    rows = s.execute(
        text(
            "SELECT h.player_id, p.player_name, SUM(h.total_value) AS gp, "
            "       SUM(h.drop_count) AS drops "
            "FROM player_npc_hourly_totals h "
            "JOIN players p ON p.player_id = h.player_id "
            "WHERE h.player_id IN :pids AND h.date_hour >= :since "
            "GROUP BY h.player_id, p.player_name "
            "ORDER BY gp DESC LIMIT :lim"
        ).bindparams(bindparam("pids", expanding=True)),
        {"pids": visible, "since": _diag_hour_key(start_day), "lim": _DIAG_TOP_LIMIT},
    ).fetchall()
    return [
        {
            "player_id": int(pid),
            "player_name": name or f"Player {pid}",
            "gp": int(gp or 0),
            "drops": int(drops or 0),
        }
        for pid, name, gp, drops in rows
    ]


def _diag_top_npcs(s, roster_ids, start_day) -> list:
    if not roster_ids:
        return []
    rows = s.execute(
        text(
            "SELECT h.npc_id, n.npc_name, SUM(h.total_value) AS gp, "
            "       SUM(h.drop_count) AS drops "
            "FROM player_npc_hourly_totals h "
            "JOIN npc_list n ON n.npc_id = h.npc_id "
            "WHERE h.player_id IN :pids AND h.date_hour >= :since "
            "GROUP BY h.npc_id, n.npc_name "
            "ORDER BY gp DESC LIMIT :lim"
        ).bindparams(bindparam("pids", expanding=True)),
        {"pids": roster_ids, "since": _diag_hour_key(start_day), "lim": _DIAG_TOP_LIMIT},
    ).fetchall()
    return [
        {
            "npc_id": int(nid),
            "npc_name": name or f"NPC {nid}",
            "gp": int(gp or 0),
            "drops": int(drops or 0),
        }
        for nid, name, gp, drops in rows
    ]


def _diag_last_tracked(s, roster_ids):
    """Newest tracked drop for anyone on the roster. The rollup's
    `last_drop_time` carries it, so this stays off `drops` entirely."""
    if not roster_ids:
        return None
    # A day's bound keeps this on the (partition, date_hour) index instead of
    # walking the roster's whole history for a MAX.
    since = _diag_hour_key(datetime.now().date() - timedelta(days=14))
    row = s.execute(
        text(
            "SELECT MAX(last_drop_time) FROM player_npc_hourly_totals "
            "WHERE player_id IN :pids AND date_hour >= :since"
        ).bindparams(bindparam("pids", expanding=True)),
        {"pids": roster_ids, "since": since},
    ).scalar()
    return int(row.timestamp()) if row else None


def _diag_members_synced_ts(s, group):
    """Last WOM roster reconcile.

    This used to read a Redis key (`wom_sync_last:{wom_id}`) that no code in
    either repo ever wrote, so every group on the site reported "never". The
    marker below is stamped by `db.ops._sync_group_from_wom`, which is the
    single path both the hourly automatic sync and the manual button run
    through. Groups fall back to `groups.date_updated` (the same function has
    always touched it) until their next sync writes the marker.
    """
    row = (
        s.query(GroupConfiguration.config_value)
        .filter(
            GroupConfiguration.group_id == group.group_id,
            GroupConfiguration.config_key == "last_wom_member_sync",
        )
        .order_by(GroupConfiguration.id)
        .first()
    )
    if row and row[0]:
        try:
            return int(datetime.fromisoformat(row[0]).timestamp())
        except (TypeError, ValueError):
            pass
    return int(group.date_updated.timestamp()) if group.date_updated else None


def _diag_warnings(s, group, coverage, last_tracked_ts, oversized) -> list:
    warnings = []
    drop_channel = (
        s.query(GroupConfiguration)
        .filter(
            GroupConfiguration.group_id == group.group_id,
            GroupConfiguration.config_key == "channel_id_to_post_loot",
        )
        .order_by(GroupConfiguration.id)
        .first()
    )
    if not drop_channel or not drop_channel.config_value:
        warnings.append(
            "No drops channel (channel_id_to_post_loot) configured — drop notifications won't post."
        )
    if not group.guild_id:
        warnings.append("No Discord guild linked to this group.")
    if not group.wom_id:
        warnings.append(
            "No WiseOldMan group linked — the member roster can't sync automatically."
        )
    if oversized:
        warnings.append(
            f"This group has {coverage['roster']:,} members — too many to summarise activity for. "
            "Only the pipeline heartbeat is shown."
        )
    elif last_tracked_ts is None:
        warnings.append(
            "No tracked drops from any member yet — nobody has the plugin installed and configured."
        )
    elif coverage["roster"] and coverage["active_7d"] == 0:
        warnings.append("No member has submitted anything in the last 7 days.")
    return warnings


# --------------------------------------------------------------------------- #
# Group icon — uploaded by group admins, stored in the /img static tree
# (www.droptracker.io/img/ → disc/static/assets/img/). The resulting
# `groups.icon_url` is consumed by the website (profile header + social-card
# metadata) and by Discord embeds (utils/embeds.py author icons).
# --------------------------------------------------------------------------- #
_IMG_BASE = "https://www.droptracker.io/img"
# routes/ → web_api/ → repo root
_ICON_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "static", "assets", "img", "group-icons",
)
_ICON_MAX_BYTES = 2 * 1024 * 1024
_ICON_MAX_DIM = 512  # static uploads larger than this are downscaled
_ICON_FORMATS = {"PNG": "png", "JPEG": "jpg", "GIF": "gif", "WEBP": "webp"}


def _delete_group_icon_files(group_id: int) -> None:
    """Remove every stored icon for the group (filenames are content-hashed,
    so replacing an icon would otherwise leave the old file behind)."""
    try:
        for name in os.listdir(_ICON_DIR):
            if name.startswith(f"{group_id}-"):
                os.unlink(os.path.join(_ICON_DIR, name))
    except FileNotFoundError:
        pass


@group_admin_bp.post("/groups/<int:group_id>/icon")
async def upload_group_icon(group_id: int):
    user_id = current_user_id()
    files = await request.files
    upload = files.get("file")
    if upload is None:
        abort_problem(422, "Invalid body", "A multipart 'file' field is required.")
    raw = upload.read()
    if len(raw) > _ICON_MAX_BYTES:
        abort_problem(422, "File too large", "Group icons are capped at 2 MB.")

    import io

    from PIL import Image, UnidentifiedImageError

    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
    except (UnidentifiedImageError, OSError, ValueError):
        abort_problem(422, "Unsupported image", "Upload a PNG, JPEG, GIF, or WEBP image.")
    ext = _ICON_FORMATS.get(im.format or "")
    if ext is None:
        abort_problem(422, "Unsupported image", "Upload a PNG, JPEG, GIF, or WEBP image.")

    if getattr(im, "is_animated", False):
        # Keep animated GIF/WEBP bytes untouched — re-encoding drops frames.
        data = raw
    else:
        # Re-encode static images to PNG: strips metadata, caps dimensions,
        # and guarantees the stored file is a plain raster.
        rgba = im.convert("RGBA")
        if max(rgba.size) > _ICON_MAX_DIM:
            rgba.thumbnail((_ICON_MAX_DIM, _ICON_MAX_DIM), Image.LANCZOS)
        buf = io.BytesIO()
        rgba.save(buf, format="PNG", optimize=True)
        data = buf.getvalue()
        ext = "png"

    import hashlib

    digest = hashlib.sha1(data).hexdigest()[:10]
    filename = f"{group_id}-{digest}.{ext}"
    icon_url = f"{_IMG_BASE}/group-icons/{filename}"

    def _apply():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_permission(s, user_id, group_id, "branding.edit", manageable_guild_ids(user_id), user=user)
            group = s.query(Group).filter(Group.group_id == group_id).first()
            if not group:
                abort_problem(404, "Group not found", f"No group with id {group_id}.")
            os.makedirs(_ICON_DIR, exist_ok=True)
            _delete_group_icon_files(group_id)
            with open(os.path.join(_ICON_DIR, filename), "wb") as fh:
                fh.write(data)
            group.icon_url = icon_url
            s.commit()

    await asyncio.to_thread(_apply)
    return private_no_store(jsonify({"icon_url": icon_url}))


@group_admin_bp.delete("/groups/<int:group_id>/icon")
async def delete_group_icon(group_id: int):
    user_id = current_user_id()

    def _apply():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_permission(s, user_id, group_id, "branding.edit", manageable_guild_ids(user_id), user=user)
            group = s.query(Group).filter(Group.group_id == group_id).first()
            if not group:
                abort_problem(404, "Group not found", f"No group with id {group_id}.")
            _delete_group_icon_files(group_id)
            group.icon_url = None
            s.commit()

    await asyncio.to_thread(_apply)
    return jsonify({"ok": True})


# --------------------------------------------------------------------------- #
# Creation wizard
# --------------------------------------------------------------------------- #
@group_admin_bp.get("/groups/wom-lookup/<int:wom_id>")
async def wom_lookup(wom_id: int):
    current_user_id()  # session required

    def _already():
        with db_session() as s:
            g = s.query(Group).filter(Group.wom_id == int(wom_id)).first()
            return g is not None

    already = await asyncio.to_thread(_already)
    try:
        from utils.wiseoldman import check_group_by_id

        group_name, member_count, _members = await check_group_by_id(int(wom_id))
    except Exception as e:
        abort_problem(502, "WOM lookup failed", str(e))

    if not group_name:
        abort_problem(404, "WOM group not found", f"No WiseOldMan group with id {wom_id}.")

    return jsonify({
        "wom_id": int(wom_id),
        "name": group_name,
        "member_count": int(member_count or 0),
        "already_registered": bool(already),
    })


async def _bot_in_guild(guild_id: str):
    """Best-effort check whether the bot is in a guild (cached in Redis)."""
    cache_key = f"bot_in_guild:{guild_id}"
    conn = _rc()
    if conn is not None:
        try:
            cached = conn.get(cache_key)
            if cached is not None:
                val = cached.decode() if isinstance(cached, (bytes, bytearray)) else cached
                return val == "1"
        except Exception:
            pass
    token = (os.getenv("BOT_TOKEN") or "").strip()
    if not token:
        return None
    try:
        import httpx

        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"https://discord.com/api/v10/guilds/{guild_id}",
                headers={"Authorization": f"Bot {token}"},
            )
        present = resp.status_code == 200
    except Exception:
        return None
    if conn is not None:
        try:
            conn.setex(cache_key, 300, "1" if present else "0")
        except Exception:
            pass
    return present


def bot_in_server_list(guild_id: str):
    """True/False from the core bot's ``bot:guilds`` list (refreshed every 5
    minutes), or None when that list is unavailable."""
    import json as _json

    conn = _rc()
    if conn is None:
        return None
    try:
        raw = conn.get("bot:guilds")
        if not raw:
            return None
        ids = {str(g.get("id")) for g in _json.loads(raw) if isinstance(g, dict)}
    except Exception:
        return None
    return str(guild_id) in ids


@group_admin_bp.get("/groups/guild-status/<guild_id>")
async def guild_status(guild_id: str):
    user_id = current_user_id()
    guild_id = str(guild_id)

    # ?refresh=1 — drop the cached bot-presence result before probing, so the
    # wizard's "I invited the bot" poll flips within one probe instead of
    # waiting out the 300s cache.
    if str(request.args.get("refresh") or "") in ("1", "true"):
        conn = _rc()
        if conn is not None:
            try:
                conn.delete(f"bot_in_guild:{guild_id}")
            except Exception:
                pass

    def _load():
        with db_session() as s:
            guild = s.query(Guild).filter(Guild.guild_id == guild_id).first()
            owns_group = False
            gid = None
            if guild and guild.group_id is not None:
                group = s.query(Group).filter(Group.group_id == guild.group_id).first()
                if group:
                    owns_group = True
                    gid = group.group_id
            return guild is not None, owns_group, gid

    have_record, owns_group, gid = await asyncio.to_thread(_load)
    # Presence comes from the bot's own server list, never from our guilds
    # table: a row survives the bot being kicked, and the welcome card writes
    # one for servers that never finished setup, so trusting it showed "the
    # bot is in this server" when it wasn't (web138a).
    # The list lags a fresh invite by up to 5 minutes, so "not listed" is
    # confirmed with a live check (cached 5 min, cleared by ?refresh=1).
    listed = bot_in_server_list(guild_id)
    bot_present = bool(listed)
    if not listed:
        verified = await _bot_in_guild(guild_id)
        if verified is not None:
            bot_present = verified

    return jsonify({
        "guild_id": guild_id,
        "bot_present": bool(bot_present),
        "owns_group": bool(owns_group),
        "group_id": gid,
    })


@group_admin_bp.post("/groups")
async def create_group():
    user_id = current_user_id()
    body = await json_body()

    name = (body.get("name") or "").strip()
    wom_id = body.get("wom_id")
    guild_id = str(body.get("guild_id") or "").strip()
    discord_url = (body.get("discord_url") or "").strip()

    if not (1 <= len(name) <= 30):
        abort_problem(422, "Invalid name", "Group name must be 1–30 characters.")
    if not isinstance(wom_id, int) or wom_id <= 0:
        abort_problem(422, "Invalid wom_id", "'wom_id' must be a positive integer.")
    if not guild_id:
        abort_problem(422, "Invalid guild_id", "'guild_id' is required.")

    # The caller must manage the target guild (MANAGE_GUILD), from login cache.
    # Fails CLOSED: an empty set means we cannot verify (user manages nothing,
    # or the 7-day cache lapsed), not that anything goes — the old
    # `if manage_ids and ...` form let anyone bind an arbitrary guild id and be
    # seeded as its owner, locking the real admins out with `guild_conflict`.
    # The wizard's server picker is fed by the same login cache, so a legitimate
    # creator always has one; re-authenticating rebuilds it.
    def _is_superadmin():
        with db_session() as s:
            return is_superadmin(load_user(s, user_id))

    if not await asyncio.to_thread(_is_superadmin):
        manage_ids = manageable_guild_ids(user_id)
        if guild_id not in manage_ids:
            abort_problem(
                403, "Forbidden",
                "You do not manage the selected Discord server. If you do, "
                "sign out and back in to refresh your server list.",
            )

    def _owner_identity():
        with db_session() as s:
            user = load_user(s, user_id)
            if not user:
                abort_problem(401, "Not authenticated", "User not found.")
            return str(user.discord_id or ""), user.username

    owner_discord_id, owner_username = await asyncio.to_thread(_owner_identity)

    try:
        from db.group_creation import create_web_group

        result = await create_web_group(
            group_name=name,
            wom_id=wom_id,
            guild_id=guild_id,
            owner_discord_id=owner_discord_id,
            owner_username=owner_username,
            # The site and the Discord Activity share this route; the BFF says which.
            created_via="activity" if body.get("surface") == "activity" else "web",
        )
    except Exception as e:
        abort_problem(500, "Group creation failed", str(e))

    if not result.get("success"):
        status = result.get("status")
        if status in ("wom_conflict", "guild_conflict", "already_registered"):
            abort_problem(409, "Group already exists", result.get("message"))
        if status == "invalid_wom":
            abort_problem(422, "Invalid WOM id", result.get("message"))
        if status == "invalid_name":
            abort_problem(422, "Invalid name", result.get("message"))
        abort_problem(500, "Group creation failed", result.get("message"))

    new_group_id = result.get("group_id")

    # group_admins owner seeding now happens inside create_web_group (all
    # creation paths). Persist the web-only discord_url config (best-effort).
    def _post_create():
        if not discord_url:
            return
        with db_session() as s:
            row = (
                s.query(GroupConfiguration)
                .filter(
                    GroupConfiguration.group_id == new_group_id,
                    GroupConfiguration.config_key == "discord_url",
                )
                .first()
            )
            if row:
                row.config_value = discord_url
            else:
                s.add(GroupConfiguration(
                    group_id=new_group_id, config_key="discord_url", config_value=discord_url
                ))
            s.commit()

    await asyncio.to_thread(_post_create)

    # The creator is the owner, so they get the plugin code now, on the page
    # they are already looking at. Best-effort: if it fails they reveal it
    # from Roles & access later, which is the same operation.
    def _issue_code():
        from db import group_verification_codes as gvc

        try:
            with db_session() as s:
                if group_owner_user_id(s, new_group_id) != user_id:
                    return None
                code = gvc.issue_code(s, new_group_id, user_id, "create")
                s.add(AuditLog(
                    actor_user_id=user_id, group_id=new_group_id,
                    action="group.verification_code.create", target=f"group:{new_group_id}",
                ))
                s.commit()
                return code
        except Exception:
            return None

    verification_code = await asyncio.to_thread(_issue_code) if new_group_id is not None else None
    return private_no_store(jsonify({
        "id": new_group_id,
        "name": result.get("group_name") or name,
        "wom_id": result.get("wom_id"),
        "guild_id": result.get("guild_id"),
        "verification_code": verification_code,
    }))
