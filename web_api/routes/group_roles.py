"""Group roles: the Members & Roles page (suggestion #275, phase 3).

  GET    /api/v1/groups/{id}/roles                      roles, catalog, holders
  POST   /api/v1/groups/{id}/roles                      create a custom role
  PATCH  /api/v1/groups/{id}/roles/{role_id}            rename / colour / permissions
  DELETE /api/v1/groups/{id}/roles/{role_id}            delete a custom role
  PUT    /api/v1/groups/{id}/roles/order                reorder (Admin stays first)
  POST   /api/v1/groups/{id}/roles/{role_id}/members    give the role to someone
  DELETE /api/v1/groups/{id}/roles/{role_id}/members    take it away
  PUT    /api/v1/groups/{id}/roles/discord-links        link Discord roles (phase 4)

Everything here needs ``roles.manage``, and every change also passes
``group_roles.can_assign``: the owner may do anything; anyone else may only
touch roles whose permissions they hold themselves, and never a role that
carries ``roles.manage``. So an admin can create a "Bank helper" role and hand
it out, but only the owner makes admins.

The Admin role is not given or taken here. It is still mirrored into the
legacy ``group_admins`` rows and the bot's ``authed_users`` list, so it keeps
going through the owner-only Ownership & access flow
(``group_admin.add_authorized_user``). Event manager is still mirrored into
``group_event_managers`` while that table exists.
"""
from __future__ import annotations

import asyncio
import re

from quart import Blueprint, jsonify
from sqlalchemy import case, func

from db import User
from db import group_roles as gr
from db.models import AuditLog, GroupEventManager, GroupRole, GroupRoleMember
from web_api.common import abort_problem, db_session, private_no_store
from web_api.deps import (
    assert_group_permission,
    current_user_id,
    group_owner_user_id,
    group_permissions,
    is_group_owner,
    json_body,
    load_user,
    manageable_guild_ids,
)

group_roles_bp = Blueprint("v1_group_roles", __name__)

_NAME_MAX = 64
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
# Generous, but a roster with hundreds of roles is a bug, not a clan.
_MAX_CUSTOM_ROLES = 25


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
class _Actor:
    """Who is asking, worked out once per request."""

    def __init__(self, s, user_id: int, group_id: int):
        self.user_id = user_id
        self.user = load_user(s, user_id)
        guild_ids = manageable_guild_ids(user_id)
        assert_group_permission(s, user_id, group_id, "roles.manage", guild_ids, user=self.user)
        self.is_owner = is_group_owner(s, user_id, group_id, user=self.user)
        self.perms = group_permissions(s, user_id, group_id, guild_ids, self.user)

    def may(self, perms) -> bool:
        return gr.can_assign(self.perms, self.is_owner, frozenset(perms))

    def require(self, perms, what: str) -> None:
        if not self.may(perms):
            abort_problem(
                403, "Forbidden",
                f"You can't {what}: it carries permissions you don't hold, or it "
                "can manage roles, which only the owner hands out.",
                extra={"code": "role_assign_forbidden"},
            )


def _roles(s, group_id: int) -> list:
    gr.ensure_system_roles(s, group_id)
    return (s.query(GroupRole)
            .filter(GroupRole.group_id == group_id)
            .order_by(case((GroupRole.system_key == gr.ADMIN, 0), else_=1),
                      GroupRole.position, GroupRole.id)
            .all())


def _role_or_404(s, group_id: int, role_id: int):
    role = (s.query(GroupRole)
            .filter(GroupRole.group_id == group_id, GroupRole.id == role_id)
            .first())
    if role is None:
        abort_problem(404, "Role not found", "That role doesn't exist in this group.")
    return role


def _is_admin_role(role) -> bool:
    return role.system_key == gr.ADMIN


def _clean_name(raw) -> str:
    name = " ".join(str(raw or "").split())
    if not name:
        abort_problem(422, "Missing name", "Give the role a name.")
    if len(name) > _NAME_MAX:
        abort_problem(422, "Name too long", f"Role names are at most {_NAME_MAX} characters.")
    return name


def _clean_color(raw):
    if raw is None or str(raw).strip() == "":
        return None
    color = str(raw).strip()
    if not _COLOR_RE.match(color):
        abort_problem(422, "Bad colour", "Use a hex colour like #c9a227.")
    return color.lower()


def _name_taken(s, group_id: int, name: str, except_id=None) -> bool:
    q = s.query(GroupRole.id).filter(
        GroupRole.group_id == group_id, func.lower(GroupRole.name) == name.lower())
    if except_id is not None:
        q = q.filter(GroupRole.id != except_id)
    return q.first() is not None


def _perms_body(body) -> frozenset:
    raw = body.get("permissions")
    if not isinstance(raw, list):
        abort_problem(422, "Missing permissions", "Send 'permissions' as a list.")
    unknown = [p for p in raw if str(p) not in gr.ALL_PERMISSIONS]
    if unknown:
        abort_problem(422, "Unknown permission", f"Not a group permission: {', '.join(map(str, unknown))}.")
    return gr.clean_permissions(raw)


def _audit(s, actor: _Actor, group_id: int, action: str, target, before=None, after=None) -> None:
    s.add(AuditLog(actor_user_id=actor.user_id, group_id=group_id, action=action,
                   target=str(target) if target is not None else None,
                   before=before, after=after))


def _resolve_person(s, identifier: str):
    """(user_or_None, discord_id_or_None) for a Discord ID or a username.

    A Discord ID nobody has signed in with yet is allowed: the role waits as a
    pending row and attaches at their first sign-in.
    """
    identifier = identifier.strip()
    if identifier.isdigit() and 15 <= len(identifier) <= 20:
        u = s.query(User).filter(User.discord_id == identifier).first()
        return u, identifier
    u = s.query(User).filter(func.lower(User.username) == identifier.lower()).first()
    if u is None:
        abort_problem(404, "User not found",
                      f"No DropTracker user named '{identifier}'. You can also add someone "
                      "by their Discord ID.")
    return u, (str(u.discord_id) if u.discord_id else None)


def _guild_roles(s, group_id: int) -> tuple:
    """(guild_id, roles, stale) from the bot's Redis cache of the group's
    server roles (same cache as the announcement ping picker). A cold cache
    asks the bot to warm it and reports stale."""
    import json as _json

    from db import Group
    from utils.redis import redis_client

    group = s.query(Group).filter(Group.group_id == group_id).first()
    guild_id = str(group.guild_id) if (group and group.guild_id) else None
    if not guild_id:
        return None, [], False
    conn = getattr(redis_client, "client", None)
    roles = None
    if conn is not None:
        try:
            raw = conn.get(f"guild:{guild_id}:roles")
            if raw:
                roles = _json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
        except Exception:
            roles = None
    if not isinstance(roles, list):
        try:
            if conn is not None:
                conn.sadd("bot:channels:refresh", guild_id)
                conn.expire("bot:channels:refresh", 300)
        except Exception:
            pass
        return guild_id, [], True
    out = []
    for r in roles:
        if not isinstance(r, dict) or not r.get("id"):
            continue
        rid = str(r["id"])
        if rid == guild_id or r.get("managed"):
            continue  # @everyone and bot/integration roles can't be linked
        out.append({"id": rid, "name": str(r.get("name") or rid), "color": r.get("color")})
    return guild_id, out, False


def _payload(s, group_id: int, actor: _Actor) -> dict:
    roles = _roles(s, group_id)
    rows = (s.query(GroupRoleMember)
            .filter(GroupRoleMember.group_id == group_id)
            .order_by(GroupRoleMember.id)
            .all())
    uids = {m.user_id for m in rows if m.user_id is not None}
    dids = {m.discord_id for m in rows if m.user_id is None and m.discord_id}
    users = {u.user_id: u for u in s.query(User).filter(User.user_id.in_(uids)).all()} if uids else {}
    by_did = ({str(u.discord_id): u for u in s.query(User).filter(User.discord_id.in_(dids)).all()}
              if dids else {})

    holders: dict[int, list] = {}
    for m in rows:
        u = users.get(m.user_id) if m.user_id is not None else by_did.get(str(m.discord_id))
        holders.setdefault(m.role_id, []).append({
            "user_id": m.user_id,
            "discord_id": m.discord_id or (str(u.discord_id) if u is not None and u.discord_id else None),
            "username": (u.username if u is not None else None) or None,
            # Added by Discord ID and never signed in: the bot honours them,
            # the website doesn't until they do.
            "pending": m.user_id is None,
        })

    links = gr.load_links(s, group_id)
    _guild_id, discord_roles, discord_stale = _guild_roles(s, group_id)
    out_roles = []
    for r in roles:
        perms = gr.role_permissions(r)
        admin = _is_admin_role(r)
        allowed = actor.may(perms)
        out_roles.append({
            "id": r.id,
            "name": r.name,
            "color": r.color,
            "position": r.position,
            "system_key": r.system_key,
            "permissions": sorted(perms),
            # Admin is always the whole catalog.
            "locked": admin,
            "can_edit": allowed and not admin,
            "can_assign": allowed and not admin,
            "can_delete": allowed and r.system_key is None,
            # Linking hands the role to everyone with that Discord role, so it
            # needs the same right as giving the role out (owner for Admin).
            "can_link": allowed,
            "discord_role_id": links["links"].get(str(r.id)),
            "members": sorted(holders.get(r.id, []),
                              key=lambda h: (h["pending"], (h["username"] or h["discord_id"] or "").lower())),
        })

    return {
        "catalog": [
            {"key": k, "label": label, "area": area, "help": help_}
            for k, (label, area, help_) in gr.PERMISSIONS.items()
        ],
        "roles": out_roles,
        "owner_user_id": group_owner_user_id(s, group_id),
        "viewer": {
            "is_owner": actor.is_owner,
            "permissions": sorted(actor.perms),
        },
        "max_custom_roles": _MAX_CUSTOM_ROLES,
        "discord_links": {
            "enabled": links["enabled"],
            # Turning linking on or off changes every linked role at once.
            "can_toggle": all(actor.may(gr.role_permissions(r)) for r in roles
                              if str(r.id) in links["links"]),
            "roles": discord_roles,
            "stale": discord_stale,
        },
    }


def _run(group_id: int, fn):
    """Open a session, resolve the actor, run ``fn``, commit, return the page."""
    user_id = current_user_id()

    def _go():
        with db_session() as s:
            # Seed the system roles inside the committed part. _payload also
            # seeds them, but after the commit, so on a group that never had
            # them the page showed role ids that were rolled back and every
            # later action on them 404'd.
            gr.ensure_system_roles(s, group_id)
            actor = _Actor(s, user_id, group_id)
            fn(s, actor)
            s.commit()
            return _payload(s, group_id, actor)

    return asyncio.to_thread(_go)


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@group_roles_bp.get("/groups/<int:group_id>/roles")
async def list_roles(group_id: int):
    return private_no_store(jsonify(await _run(group_id, lambda s, actor: None)))


@group_roles_bp.post("/groups/<int:group_id>/roles")
async def create_role(group_id: int):
    body = await json_body()

    def _create(s, actor):
        name = _clean_name(body.get("name"))
        color = _clean_color(body.get("color"))
        perms = _perms_body(body) if "permissions" in body else frozenset()
        actor.require(perms, "create that role")
        customs = (s.query(func.count(GroupRole.id))
                   .filter(GroupRole.group_id == group_id, GroupRole.system_key.is_(None))
                   .scalar() or 0)
        if customs >= _MAX_CUSTOM_ROLES:
            abort_problem(409, "Too many roles", f"A group can have up to {_MAX_CUSTOM_ROLES} custom roles.")
        if _name_taken(s, group_id, name):
            abort_problem(409, "Name taken", "There's already a role with that name.")
        top = (s.query(func.max(GroupRole.position)).filter(GroupRole.group_id == group_id).scalar()) or 0
        role = GroupRole(group_id=group_id, name=name, color=color, position=int(top) + 1,
                         system_key=None, permissions=gr.dump_permissions(perms),
                         created_by=actor.user_id)
        s.add(role)
        s.flush()
        _audit(s, actor, group_id, "group.role.create", role.id,
               after=f"name={name} perms={','.join(sorted(perms))}")

    return jsonify(await _run(group_id, _create))


@group_roles_bp.patch("/groups/<int:group_id>/roles/<int:role_id>")
async def update_role(group_id: int, role_id: int):
    body = await json_body()

    def _update(s, actor):
        role = _role_or_404(s, group_id, role_id)
        if _is_admin_role(role):
            abort_problem(409, "Admin can't be changed",
                          "Admin always holds every permission. Make a custom role instead.")
        old = gr.role_permissions(role)
        actor.require(old, "change that role")
        changes = []
        if "name" in body:
            name = _clean_name(body.get("name"))
            if role.system_key is not None and name != role.name:
                abort_problem(409, "Built-in role", "Built-in roles keep their names.")
            if _name_taken(s, group_id, name, except_id=role.id):
                abort_problem(409, "Name taken", "There's already a role with that name.")
            if name != role.name:
                changes.append(f"name {role.name}->{name}")
                role.name = name
        if "color" in body:
            role.color = _clean_color(body.get("color"))
        if "permissions" in body:
            new = _perms_body(body)
            actor.require(old | new, "give that role those permissions")
            if new != old:
                changes.append(f"perms {','.join(sorted(old))}->{','.join(sorted(new))}")
                role.permissions = gr.dump_permissions(new)
        s.flush()
        if changes:
            _audit(s, actor, group_id, "group.role.update", role.id, after="; ".join(changes))

    return jsonify(await _run(group_id, _update))


@group_roles_bp.delete("/groups/<int:group_id>/roles/<int:role_id>")
async def delete_role(group_id: int, role_id: int):
    def _delete(s, actor):
        role = _role_or_404(s, group_id, role_id)
        if role.system_key is not None:
            abort_problem(409, "Built-in role", "Built-in roles can't be deleted.")
        actor.require(gr.role_permissions(role), "delete that role")
        n = (s.query(GroupRoleMember)
             .filter(GroupRoleMember.role_id == role.id)
             .delete(synchronize_session=False))
        doc = gr.load_links(s, group_id)
        if doc["links"].pop(str(role.id), None):
            gr.save_links(s, group_id, doc)
        _audit(s, actor, group_id, "group.role.delete", role.id,
               before=f"name={role.name} members={n}")
        s.delete(role)
        s.flush()

    return jsonify(await _run(group_id, _delete))


@group_roles_bp.put("/groups/<int:group_id>/roles/order")
async def reorder_roles(group_id: int):
    body = await json_body()
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        abort_problem(422, "Bad order", "Send 'ids' as a list of role ids.")

    def _order(s, actor):
        roles = {r.id: r for r in _roles(s, group_id)}
        if set(ids) != {rid for rid, r in roles.items() if not _is_admin_role(r)}:
            abort_problem(422, "Bad order", "List every role except Admin, once each.")
        for pos, rid in enumerate(ids, start=1):
            roles[rid].position = pos
        s.flush()
        _audit(s, actor, group_id, "group.role.reorder", None, after=",".join(map(str, ids)))

    return jsonify(await _run(group_id, _order))


@group_roles_bp.post("/groups/<int:group_id>/roles/<int:role_id>/members")
async def add_role_member(group_id: int, role_id: int):
    body = await json_body()
    identifier = str(body.get("identifier") or "").strip()
    if not identifier:
        abort_problem(422, "Missing identifier", "Provide a Discord ID or DropTracker username.")

    def _add(s, actor):
        role = _role_or_404(s, group_id, role_id)
        if _is_admin_role(role):
            abort_problem(409, "Use Ownership & access",
                          "Admins are added by the owner on the Ownership & access tab.")
        actor.require(gr.role_permissions(role), "give out that role")
        target, discord_id = _resolve_person(s, identifier)
        result = gr.grant_role(
            s, group_id, role,
            user_id=target.user_id if target is not None else None,
            discord_id=discord_id, granted_by=actor.user_id,
        )
        if result.reason == "owner":
            abort_problem(409, "That's the owner", "The owner already holds every permission.")
        if result.reason == "covered":
            abort_problem(409, "Already covered",
                          f"They already hold {result.covered_by}, which includes everything this role gives.",
                          extra={"code": "role_covered", "covered_by": result.covered_by})
        if role.system_key == gr.EVENT_MANAGER and target is not None:
            exists = (s.query(GroupEventManager)
                      .filter(GroupEventManager.group_id == group_id,
                              GroupEventManager.user_id == target.user_id).first())
            if exists is None:
                s.add(GroupEventManager(group_id=group_id, user_id=target.user_id,
                                        granted_by=actor.user_id))
        _audit(s, actor, group_id, "group.role.grant",
               target.user_id if target is not None else discord_id,
               after=f"role={role.name}" + (f" replaced={','.join(result.replaced)}" if result.replaced else ""))

    return jsonify(await _run(group_id, _add))


@group_roles_bp.delete("/groups/<int:group_id>/roles/<int:role_id>/members")
async def remove_role_member(group_id: int, role_id: int):
    body = await json_body()
    target_user_id = body.get("user_id")
    if target_user_id is not None and (not isinstance(target_user_id, int) or isinstance(target_user_id, bool)):
        abort_problem(422, "Bad user_id", "'user_id' must be a number.")
    discord_id = str(body.get("discord_id") or "").strip() or None
    if target_user_id is None and not discord_id:
        abort_problem(422, "Missing target", "Provide 'user_id' or 'discord_id'.")

    def _remove(s, actor):
        role = _role_or_404(s, group_id, role_id)
        if _is_admin_role(role):
            abort_problem(409, "Use Ownership & access",
                          "Admins are removed by the owner on the Ownership & access tab.")
        actor.require(gr.role_permissions(role), "take away that role")
        n = gr.revoke_role(s, group_id, role, user_id=target_user_id, discord_id=discord_id)
        if not n:
            abort_problem(404, "Not a holder", "That person doesn't hold this role.")
        if role.system_key == gr.EVENT_MANAGER and target_user_id is not None:
            (s.query(GroupEventManager)
             .filter(GroupEventManager.group_id == group_id,
                     GroupEventManager.user_id == target_user_id)
             .delete(synchronize_session=False))
        _audit(s, actor, group_id, "group.role.revoke",
               target_user_id if target_user_id is not None else discord_id,
               before=f"role={role.name}")

    return jsonify(await _run(group_id, _remove))


@group_roles_bp.put("/groups/<int:group_id>/roles/discord-links")
async def set_discord_links(group_id: int):
    """Link site roles to Discord roles, and switch linking on or off.

    Body: ``{"enabled": bool?, "links": {"<role id>": "<discord role id>" | null}?}``.
    Only the roles named in ``links`` change. Bot commands read the links from
    the interaction; the website itself never sees Discord roles.
    """
    body = await json_body()
    enabled = body.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        abort_problem(422, "Bad enabled", "'enabled' must be true or false.")
    changes = body.get("links") or {}
    if not isinstance(changes, dict):
        abort_problem(422, "Bad links", "'links' must map role ids to Discord role ids.")

    def _set(s, actor):
        doc = gr.load_links(s, group_id)
        roles = {str(r.id): r for r in _roles(s, group_id)}
        guild_id, discord_roles, stale = _guild_roles(s, group_id)
        known = {r["id"] for r in discord_roles}
        notes = []
        for rid, did in changes.items():
            role = roles.get(str(rid))
            if role is None:
                abort_problem(404, "Role not found", "That role doesn't exist in this group.")
            actor.require(gr.role_permissions(role), "link that role")
            if did is None or str(did).strip() == "":
                if doc["links"].pop(str(role.id), None):
                    notes.append(f"{role.name}->none")
                continue
            did = str(did).strip()
            if not did.isdigit() or did == guild_id:
                abort_problem(422, "Bad Discord role", "Pick one of your server's roles.")
            if not stale and known and did not in known:
                abort_problem(422, "Unknown Discord role", "That role isn't in your Discord server.")
            doc["links"][str(role.id)] = did
            notes.append(f"{role.name}->{did}")
        if enabled is not None and enabled != doc["enabled"]:
            for rid in doc["links"]:
                if rid in roles:
                    actor.require(gr.role_permissions(roles[rid]), "switch linking for those roles")
            doc["enabled"] = enabled
            notes.append(f"enabled={enabled}")
        # Links to roles that no longer exist are dropped on the way past.
        doc["links"] = {k: v for k, v in doc["links"].items() if k in roles}
        gr.save_links(s, group_id, doc)
        if notes:
            _audit(s, actor, group_id, "group.role.discord_link", None, after="; ".join(notes))

    return jsonify(await _run(group_id, _set))
