"""Clan audit log: who changed what on a group's admin pages.

  GET /api/v1/groups/{id}/audit
      ?category=settings|appearance|access|members|bank
      &actor_user_id=&q=&page=&limit=

Full group admins only (``assert_group_admin``): the log names admins and
covers access changes, so a role holding one permission does not open it.

Reads the shared ``audit_log`` table. Rows are chosen by an ALLOWLIST of
actions (``CATEGORIES``), because staff actions carry a ``group_id`` too
(account reassignments, data removals, server moves) and must not surface
here. A new group-admin action therefore has to be added below to show up.
Event actions are left out: each event has its own Audit tab
(``event_audit.py``). Points changes are not in ``audit_log`` at all.
"""
from __future__ import annotations

import asyncio
import json
import re

from quart import Blueprint, jsonify, request
from sqlalchemy import LargeBinary, and_, cast, func, not_, or_

from db import AuditLog, Player, User
from web_api.common import abort_problem, db_session, parse_page, private_no_store
from web_api.config_registry import SENSITIVE_KEYS, all_config_keys, get_config_field
from web_api.deps import (
    assert_group_admin,
    current_user_id,
    load_user,
    manageable_guild_ids,
)

group_audit_bp = Blueprint("v1_group_audit", __name__)

_CONFIG_ACTIONS = (
    "config.update",
    "config.update.discord",
    "config.update.discord.clan_bridge",
)

# category -> actions; an entry ending in "." matches everything under it.
CATEGORIES: dict[str, tuple[str, ...]] = {
    "settings": _CONFIG_ACTIONS + (
        "board.repost",
        "notification_blacklist.",
        "notification_always_list.",
    ),
    "appearance": (
        "embeds.",
        "notification_layouts.",
        "notification_footers.",
        "hof_layout.",
        "recap_design.",
        "recap.",
        "wrapped_design.",
        "bot_profile.",
        "submit_card.",
        "page_layout.",
        "site.",
    ),
    "access": (
        "group.admin.",
        "group.admin_policy.",
        "group.event_manager.",
        "group.role.",
        "group.ownership.",
        "group.verification_code.",
        "api_key.",
        "plugin_admin.link",
    ),
    "members": (
        "group.member.",
        "member_messages.",
        "manual_submission.",
    ),
    # Not group.bank.coffer: the bot writes one per in-game deposit, and the
    # Bank page already lists them.
    "bank": (
        "group.bank.record",
        "group.bank.update",
        "group.bank.delete",
        "group.bank.transfer",
    ),
}

# Actions whose before/after may be shown. The rest hold internal ids or
# bookkeeping ("user=12 discord=34"); their subject says what matters.
_PAYLOAD_ACTIONS = _CONFIG_ACTIONS + (
    "notification_",
    "embeds.",
    "hof_layout.",
    "recap_design.",
    "wrapped_design.",
    "bot_profile.",
    "submit_card.",
    "site.update",
    "group.admin_policy.",
    "group.role.grant",
    "group.role.revoke",
    "group.role.create",
    "group.role.update",
    "group.role.delete",
    "group.bank.",
)

_USER_TARGET_PREFIXES = (
    "group.admin.",
    "group.event_manager.",
    "group.ownership.",
    "group.role.grant",
    "group.role.revoke",
)

# A webhook URL is a credential, and a few old saves pasted one into a
# channel setting.
_WEBHOOK_RE = re.compile(r"(https?://[^\s\"']*?/api/(?:v\d+/)?webhooks/)[^\s\"'\\]+", re.I)


def category_for(action: str) -> str | None:
    for category, patterns in CATEGORIES.items():
        for p in patterns:
            if action == p or (p.endswith(".") and action.startswith(p)):
                return category
    return None


def _actions_clause(categories):
    exact, clauses = [], []
    for category in categories:
        for p in CATEGORIES[category]:
            if p.endswith("."):
                clauses.append(AuditLog.action.startswith(p, autoescape=True))
            else:
                exact.append(p)
    if exact:
        clauses.append(AuditLog.action.in_(exact))
    return or_(*clauses)


def _changed_clause():
    """Drop config rows whose value did not change (a save logs every key it
    was sent). Masked values read "***" on both sides, so those always stay.
    Compared as bytes: the column's collation ignores case."""
    def raw(col):
        return cast(func.coalesce(col, ""), LargeBinary)

    return or_(
        not_(AuditLog.action.in_(_CONFIG_ACTIONS)),
        AuditLog.before == "***",
        raw(AuditLog.before) != raw(AuditLog.after),
    )


def _config_key(row) -> str | None:
    target = row.target or ""
    if target == "groups.group_name":
        return "group_name"
    if target.startswith("group_configurations."):
        return target.split(".", 1)[1]
    return None


def _payload(row, value, key):
    if value is None or not row.action.startswith(_PAYLOAD_ACTIONS):
        return None
    if key in SENSITIVE_KEYS:
        return "***"
    if row.action.startswith("config.update.discord"):
        # The bot's writer stores JSON ('"1234"'), the site stores plain text.
        try:
            decoded = json.loads(value)
        except ValueError:
            decoded = value
        if isinstance(decoded, bool):
            value = "true" if decoded else "false"
        elif isinstance(decoded, (str, int, float)):
            value = str(decoded)
    return _WEBHOOK_RE.sub(r"\1***", value)


def _subject(row, users_by_id, users_by_discord, players, roles) -> str | None:
    """What the row is about, in words. Config rows use ``setting`` instead."""
    action, target = row.action, row.target or ""
    if action.startswith(_USER_TARGET_PREFIXES):
        # Roles can be given to a Discord id that has never signed in.
        if target.isdigit():
            return (users_by_discord.get(target) if len(target) > 15
                    else users_by_id.get(int(target))) or target
        return target or None
    if action.startswith("group.role."):
        return roles.get(int(target)) if target.isdigit() else None
    if action.startswith("group.member."):
        pid = target.rsplit(":", 1)[-1]
        return players.get(int(pid)) if pid.isdigit() else None
    if action.startswith("member_messages.") or action == "plugin_admin.link":
        return row.after or row.before
    if action.startswith(("group_embeds", "embeds.", "notification_", "recap", "site.")):
        return target.rsplit(".", 1)[-1] if "." in target else None
    return None


def _names(s, rows):
    """Batched name lookups for the subjects of one page of rows."""
    from db.models import GroupRole

    user_ids = {r.actor_user_id for r in rows if r.actor_user_id is not None}
    discord_ids, player_ids, role_ids = set(), set(), set()
    for r in rows:
        target = r.target or ""
        if r.action.startswith(_USER_TARGET_PREFIXES):
            if target.isdigit():
                discord_ids.add(target) if len(target) > 15 else user_ids.add(int(target))
        elif r.action.startswith("group.role.") and target.isdigit():
            role_ids.add(int(target))
        elif r.action.startswith("group.member."):
            pid = target.rsplit(":", 1)[-1]
            if pid.isdigit():
                player_ids.add(int(pid))

    def pairs(key, value, ids):
        return dict(s.query(key, value).filter(key.in_(ids)).all()) if ids else {}

    return (
        pairs(User.user_id, User.username, user_ids),
        {str(k): v for k, v in pairs(User.discord_id, User.username, discord_ids).items()},
        pairs(Player.player_id, Player.player_name, player_ids),
        pairs(GroupRole.id, GroupRole.name, role_ids),
    )


def _search_clause(q: str):
    """Matches the setting's label as the admin sees it, or the raw action /
    target. Never the payload: a masked value must not be searchable."""
    needle = q.lower()
    targets = [
        f"group_configurations.{key}" for key in all_config_keys()
        if needle in str((get_config_field(key) or {}).get("label") or "").lower()
    ]
    clauses = [
        AuditLog.target.contains(q, autoescape=True),
        AuditLog.action.contains(q, autoescape=True),
    ]
    if targets:
        clauses.append(AuditLog.target.in_(targets))
    return or_(*clauses)


@group_audit_bp.get("/groups/<int:group_id>/audit")
async def group_audit(group_id: int):
    user_id = current_user_id()
    category = (request.args.get("category") or "").strip()
    if category and category not in CATEGORIES:
        abort_problem(422, "Invalid category", f"Valid: {sorted(CATEGORIES)}.")
    actor_raw = (request.args.get("actor_user_id") or "").strip()
    if actor_raw and not (actor_raw.isascii() and actor_raw.isdigit()):
        abort_problem(422, "Invalid actor_user_id", "'actor_user_id' must be an integer.")
    q = (request.args.get("q") or "").strip()[:100]
    page, limit = parse_page(request, default_limit=50, max_limit=100)

    def _load():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_admin(s, user_id, group_id, manageable_guild_ids(user_id), user=user)

            visible = and_(AuditLog.group_id == group_id,
                           _actions_clause(CATEGORIES), _changed_clause())
            actor_ids = [a for (a,) in s.query(AuditLog.actor_user_id)
                         .filter(visible, AuditLog.actor_user_id.isnot(None)).distinct()]
            actors = [
                {"user_id": uid, "username": name}
                for uid, name in s.query(User.user_id, User.username)
                .filter(User.user_id.in_(actor_ids)).all()
            ] if actor_ids else []
            actors.sort(key=lambda a: (a["username"] or "").lower())

            query = s.query(AuditLog).filter(visible)
            if category:
                query = query.filter(_actions_clause([category]))
            if actor_raw:
                query = query.filter(AuditLog.actor_user_id == int(actor_raw))
            if q:
                query = query.filter(_search_clause(q))
            total = query.count()
            rows = (query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
                    .offset((page - 1) * limit).limit(limit).all())

            names = _names(s, rows)
            entries = []
            for r in rows:
                key = _config_key(r)
                entries.append({
                    "id": r.id,
                    "created_at": int(r.created_at.timestamp()) if r.created_at else None,
                    "category": category_for(r.action),
                    "action": r.action,
                    # null = the bot did it itself.
                    "actor": ({"user_id": r.actor_user_id,
                               "username": names[0].get(r.actor_user_id)}
                              if r.actor_user_id is not None else None),
                    "setting": key,
                    "subject": None if key else _subject(r, *names),
                    "before": _payload(r, r.before, key),
                    "after": _payload(r, r.after, key),
                })
            return {
                "entries": entries,
                "actors": actors,
                "meta": {"page": page, "limit": limit, "total": int(total)},
            }

    return private_no_store(jsonify(await asyncio.to_thread(_load)))
