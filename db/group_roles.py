"""Group roles and permissions (web172a, suggestion #275).

The one place that answers "which permissions does this role carry" and "may
this person be given that role". Shared by the website API and (phase 4) the
Discord bot, so it lives in ``db`` and imports nothing from ``web_api``.

Model, owner's decisions 2026-12-06:

* A group has ONE owner (the ``group_admins`` owner row, web86a). The owner
  holds every permission and holds no roles.
* Everyone else gets permissions only through roles. Three system roles exist
  in every group (Admin, Staff, Event manager) and groups may add their own.
  Custom roles are free for every group.
* A person may hold several roles, but never a redundant one: a role whose
  permissions are all covered by a role they already hold is refused, and
  giving them a role that covers one they hold replaces it.
* Owner-only powers (billing, deleting the group, data removal, handing the
  group over) are not in the catalog, so no role can ever carry them.

Phase 1 wrote roles beside the legacy grants (``group_admins`` admin rows,
``group_event_managers``, ``authed_users``); ``scripts/group_roles_sync.py``
backfills existing groups and reports any drift between the two.

Phase 2: website access reads permissions (``web_api.deps.group_permissions``).
The legacy grants are still written, so the Admin role and a ``group_admins``
admin row always agree and ``assert_group_admin`` still means "holds Admin".
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Optional

# --------------------------------------------------------------------------- #
# Catalog
# --------------------------------------------------------------------------- #
# key -> (label, area, help). Order is display order. Coarse on purpose: one
# flag per area of the admin site, not one per endpoint.
PERMISSIONS: dict[str, tuple[str, str, str]] = {
    "members.view": ("View members", "Members",
                     "See the member list: who linked Discord and who runs the plugin."),
    "members.manage": ("Manage members", "Members",
                       "Hide members, block their messages, run a WiseOldMan sync."),
    "bank.view": ("View clan bank", "Bank", "See the clan bank and donations."),
    "bank.manage": ("Manage clan bank", "Bank", "Add, edit and approve bank entries."),
    "submissions.view": ("View submissions", "Submissions",
                         "See the manual submission queue and history."),
    "submissions.review": ("Review submissions", "Submissions",
                           "Approve or deny manual submissions."),
    "points.manage": ("Manage clan points", "Points",
                      "Award and remove points and change point rules."),
    "events.manage": ("Manage events", "Events",
                      "Create and run events: tasks, teams, boards, prizes, Discord posts."),
    "announcements.post": ("Post announcements", "Announcements",
                           "Write and send announcements to the clan."),
    "settings.edit": ("Edit settings", "Settings",
                      "Group settings, notification channels, embeds, layouts, lootboard, Hall of Fame."),
    "branding.edit": ("Edit branding", "Branding", "The group's website and page builder."),
    "integrations.manage": ("Manage integrations", "Integrations",
                            "API keys, the bot profile and plugin settings."),
    "diagnostics.view": ("View diagnostics", "Diagnostics", "The group's diagnostics panel."),
    "roles.manage": ("Manage roles", "Roles",
                     "Give and take roles that carry only permissions they hold themselves. "
                     "Roles that can manage roles are given by the owner."),
}

ALL_PERMISSIONS: frozenset[str] = frozenset(PERMISSIONS)

# Powers no role can carry. Kept here so a check for one of them is answered
# "owner only" rather than "unknown permission".
OWNER_ONLY: frozenset[str] = frozenset({
    "billing.manage",
    "group.delete",
    "group.data_removal",
    "group.transfer",
})

ADMIN, STAFF, EVENT_MANAGER = "admin", "staff", "event_manager"


@dataclass(frozen=True)
class SystemRole:
    key: str
    name: str
    position: int
    permissions: frozenset[str]
    # Admin's permissions are fixed: it is "everything but ownership", and the
    # legacy group_admins mirror depends on that while it exists.
    locked: bool = False


SYSTEM_ROLES: dict[str, SystemRole] = {
    ADMIN: SystemRole(ADMIN, "Admin", 0, ALL_PERMISSIONS, locked=True),
    STAFF: SystemRole(STAFF, "Staff", 1,
                      frozenset({"members.view", "bank.view", "submissions.view"})),
    # Event managers also post announcements (phase 2, owner's plan).
    EVENT_MANAGER: SystemRole(EVENT_MANAGER, "Event manager", 2,
                              frozenset({"events.manage", "announcements.post"})),
}


def clean_permissions(values: Iterable) -> frozenset[str]:
    """Catalog keys only; unknown and owner-only keys are dropped."""
    return frozenset(str(v) for v in (values or ()) if str(v) in ALL_PERMISSIONS)


def parse_permissions(raw: Optional[str]) -> Optional[frozenset[str]]:
    """The stored JSON list, or None when the column is empty/unreadable."""
    if raw is None or str(raw).strip() == "":
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    return clean_permissions(data)


def dump_permissions(perms: Iterable[str]) -> str:
    return json.dumps(sorted(clean_permissions(perms)))


def role_permissions(role) -> frozenset[str]:
    """What a ``GroupRole`` row grants.

    System roles with nothing stored follow the code default; Admin always
    grants the whole catalog.
    """
    key = getattr(role, "system_key", None)
    system = SYSTEM_ROLES.get(key) if key else None
    if system is not None and system.locked:
        return system.permissions
    stored = parse_permissions(getattr(role, "permissions", None))
    if stored is None:
        return system.permissions if system is not None else frozenset()
    return stored


# --------------------------------------------------------------------------- #
# Pure rules
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class AssignmentPlan:
    """The outcome of giving a role to someone who holds ``held``.

    ``ok`` False means the role adds nothing: ``covered_by`` names the held
    role that already grants all of it (or the role itself, if already held).
    ``replaces`` lists held roles the new role fully covers; they are removed
    so the roster never shows a role that does nothing.
    """

    ok: bool
    covered_by: Optional[int] = None
    replaces: tuple[int, ...] = field(default_factory=tuple)


def plan_assignment(
    held: Mapping[int, frozenset[str]],
    role_id: int,
    perms: frozenset[str],
) -> AssignmentPlan:
    if role_id in held:
        return AssignmentPlan(ok=False, covered_by=role_id)
    for rid, have in sorted(held.items()):
        if perms <= have:
            return AssignmentPlan(ok=False, covered_by=rid)
    replaces = tuple(sorted(rid for rid, have in held.items() if have <= perms))
    return AssignmentPlan(ok=True, replaces=replaces)


def redundant_rows(rows: list) -> set:
    """Pure: ids of rows to drop from ``[(row_id, perms), ...]`` (oldest first)
    so no remaining row is covered by another. Of identical roles the oldest
    stays."""
    doomed = set()
    for i, (rid, p) in enumerate(rows):
        for j, (oid, q) in enumerate(rows):
            if i == j or oid in doomed:
                continue
            if p < q or (p == q and j < i):
                doomed.add(rid)
                break
    return doomed


def can_assign(actor_perms: frozenset[str], actor_is_owner: bool, perms: frozenset[str]) -> bool:
    """May the actor give (or take away) a role carrying ``perms``?

    The owner may give anything. Anyone else needs ``roles.manage`` and may
    only hand out permissions they hold themselves, and never ``roles.manage``
    itself, so admins can appoint event managers or staff but only the owner
    appoints admins (the web86a rule).
    """
    if actor_is_owner:
        return True
    if "roles.manage" not in actor_perms:
        return False
    if "roles.manage" in perms:
        return False
    return perms <= actor_perms


def union_permissions(roles: Iterable) -> frozenset[str]:
    out: set[str] = set()
    for r in roles:
        out |= role_permissions(r)
    return frozenset(out)


# --------------------------------------------------------------------------- #
# Session-bound service. Callers own the transaction (flush only, no commit).
# --------------------------------------------------------------------------- #
def ensure_system_roles(s, group_id: int) -> dict:
    """The group's system roles by key, creating any that are missing."""
    from db.models import GroupRole

    rows = (s.query(GroupRole)
            .filter(GroupRole.group_id == group_id, GroupRole.system_key.isnot(None))
            .all())
    by_key = {r.system_key: r for r in rows}
    created = False
    for key, spec in SYSTEM_ROLES.items():
        if key in by_key:
            continue
        row = GroupRole(group_id=group_id, name=spec.name, position=spec.position,
                        system_key=key, permissions=None)
        s.add(row)
        by_key[key] = row
        created = True
    if created:
        s.flush()
    return by_key


def _owner_user_id(s, group_id: int) -> Optional[int]:
    from db.models import GroupAdmin

    row = (s.query(GroupAdmin.user_id)
           .filter(GroupAdmin.group_id == group_id, GroupAdmin.role == "owner")
           .first())
    return int(row[0]) if row else None


def _memberships(s, group_id: int, user_id: Optional[int], discord_id: Optional[str]) -> list:
    """(member_row, role_row) pairs this person holds in the group, matched by
    user_id or by Discord ID (pending rows carry only the latter)."""
    from sqlalchemy import or_

    from db.models import GroupRole, GroupRoleMember

    conds = []
    if user_id is not None:
        conds.append(GroupRoleMember.user_id == int(user_id))
    if discord_id:
        conds.append(GroupRoleMember.discord_id == str(discord_id))
    if not conds:
        return []
    return (s.query(GroupRoleMember, GroupRole)
            .join(GroupRole, GroupRole.id == GroupRoleMember.role_id)
            .filter(GroupRoleMember.group_id == group_id, or_(*conds))
            .all())


@dataclass
class GrantResult:
    changed: bool
    reason: str = ""          # "", "owner", "covered"
    covered_by: Optional[str] = None  # name of the role that already covers it
    replaced: tuple[str, ...] = ()


def grant_role(
    s,
    group_id: int,
    role,
    *,
    user_id: Optional[int] = None,
    discord_id: Optional[str] = None,
    granted_by: Optional[int] = None,
) -> GrantResult:
    """Give ``role`` (a GroupRole row, or a system key) to a person.

    Applies the redundancy rule. A pending row (Discord ID only) is upgraded in
    place when the same person now has a ``user_id``. The owner is never given
    a role.
    """
    from db.models import GroupRoleMember

    if user_id is None and not discord_id:
        raise ValueError("grant_role needs user_id or discord_id")
    discord_id = str(discord_id) if discord_id else None
    if isinstance(role, str):
        role = ensure_system_roles(s, group_id)[role]

    owner = _owner_user_id(s, group_id)
    if user_id is not None and owner is not None and int(user_id) == owner:
        return GrantResult(changed=False, reason="owner")

    pairs = _memberships(s, group_id, user_id, discord_id)
    if user_id is None:
        # A pending (bot-only) grant never displaces what the same person
        # holds on the website; it only competes with other pending rows.
        pairs = [(m, r) for m, r in pairs if m.user_id is None]
    changed = False
    # Fill user_id on this person's pending rows first, so the same person is
    # never counted twice.
    if user_id is not None:
        have = {r.id for m, r in pairs if m.user_id is not None}
        kept = []
        for m, r in pairs:
            if m.user_id is None:
                if r.id in have:
                    s.delete(m)  # duplicate of a row they already hold
                    changed = True
                    continue
                m.user_id = int(user_id)
                have.add(r.id)
                changed = True
            kept.append((m, r))
        pairs = kept

    held = {r.id: role_permissions(r) for _m, r in pairs}
    names = {r.id: r.name for _m, r in pairs}
    perms = role_permissions(role)
    plan = plan_assignment(held, role.id, perms)
    if not plan.ok:
        if changed:
            s.flush()
        return GrantResult(changed=changed, reason="covered",
                           covered_by=names.get(plan.covered_by, role.name))

    replaced = []
    for m, r in pairs:
        if r.id in plan.replaces:
            s.delete(m)
            replaced.append(r.name)
    s.flush()
    s.add(GroupRoleMember(role_id=role.id, group_id=group_id,
                          user_id=int(user_id) if user_id is not None else None,
                          discord_id=discord_id, granted_by=granted_by))
    s.flush()
    return GrantResult(changed=True, replaced=tuple(replaced))


def revoke_role(
    s,
    group_id: int,
    role,
    *,
    user_id: Optional[int] = None,
    discord_id: Optional[str] = None,
) -> int:
    """Take ``role`` (row or system key) from a person; returns rows removed."""
    if isinstance(role, str):
        role = ensure_system_roles(s, group_id)[role]
    n = 0
    for m, r in _memberships(s, group_id, user_id, str(discord_id) if discord_id else None):
        if r.id == role.id:
            s.delete(m)
            n += 1
    if n:
        s.flush()
    return n


def revoke_all(s, group_id: int, *, user_id: Optional[int] = None,
               discord_id: Optional[str] = None) -> int:
    """Remove every role a person holds in the group (e.g. on becoming owner)."""
    n = 0
    for m, _r in _memberships(s, group_id, user_id, str(discord_id) if discord_id else None):
        s.delete(m)
        n += 1
    if n:
        s.flush()
    return n


def activate_pending(s, group_id: int, user) -> int:
    """At sign-in: attach ``user_id`` to rows that only knew their Discord ID."""
    from db.models import GroupRoleMember

    did = str(getattr(user, "discord_id", "") or "").strip()
    if not did:
        return 0
    rows = (s.query(GroupRoleMember)
            .filter(GroupRoleMember.group_id == group_id,
                    GroupRoleMember.discord_id == did,
                    GroupRoleMember.user_id.is_(None))
            .all())
    held = {
        rid for (rid,) in s.query(GroupRoleMember.role_id)
        .filter(GroupRoleMember.group_id == group_id,
                GroupRoleMember.user_id == user.user_id)
        .all()
    }
    for r in rows:
        if r.role_id in held:
            s.delete(r)  # they already hold it under their account
        else:
            r.user_id = user.user_id
            held.add(r.role_id)
    if rows:
        s.flush()
        prune_redundant(s, group_id, user.user_id)
    return len(rows)


def prune_redundant(s, group_id: int, user_id: int) -> list[str]:
    """Drop roles a signed-in user holds that another of their roles covers.

    Needed where two grants meet without going through ``grant_role``, e.g. a
    pending bot-only Admin row attaching at sign-in to someone who was already
    an event manager. Of two identical roles the older row is kept.
    """
    from db.models import GroupRole, GroupRoleMember

    pairs = (s.query(GroupRoleMember, GroupRole)
             .join(GroupRole, GroupRole.id == GroupRoleMember.role_id)
             .filter(GroupRoleMember.group_id == group_id,
                     GroupRoleMember.user_id == int(user_id))
             .order_by(GroupRoleMember.id)
             .all())
    doomed = redundant_rows([(m.id, role_permissions(r)) for m, r in pairs])
    dropped = []
    for m, r in pairs:
        if m.id in doomed:
            s.delete(m)
            dropped.append(r.name)
    if dropped:
        s.flush()
    return dropped


def user_roles(s, group_id: int, user_id: int) -> list:
    """The roles a signed-in user holds in the group (pending rows excluded)."""
    from db.models import GroupRole, GroupRoleMember

    if user_id is None:
        return []
    return (s.query(GroupRole)
            .join(GroupRoleMember, GroupRoleMember.role_id == GroupRole.id)
            .filter(GroupRoleMember.group_id == group_id,
                    GroupRoleMember.user_id == int(user_id))
            .all())


def user_permissions(s, group_id: int, user_id: int) -> frozenset[str]:
    return union_permissions(user_roles(s, group_id, user_id))


def permissions_by_group(s, user_id: int) -> dict[int, frozenset[str]]:
    """What a signed-in user's roles grant, per group, in one query. Groups
    where they hold no role are absent. Ownership, MANAGE_GUILD and site staff
    are not roles: ``web_api.deps.group_permissions`` adds those."""
    from db.models import GroupRole, GroupRoleMember

    if user_id is None:
        return {}
    rows = (s.query(GroupRoleMember.group_id, GroupRole)
            .join(GroupRole, GroupRole.id == GroupRoleMember.role_id)
            .filter(GroupRoleMember.user_id == int(user_id))
            .all())
    out: dict[int, set[str]] = {}
    for gid, role in rows:
        out.setdefault(int(gid), set()).update(role_permissions(role))
    return {gid: frozenset(perms) for gid, perms in out.items()}


# --------------------------------------------------------------------------- #
# Discord role links + the bot's view (phase 4)
# --------------------------------------------------------------------------- #
# One JSON document per group in group_configurations, always in long_value:
#   {"enabled": false, "links": {"<site role id>": "<discord role id>"}}
# Off by default. When on, anyone holding a linked Discord role in the group's
# server counts as holding the site role for bot commands. It is read from the
# interaction itself (the member's roles come with every slash command), so no
# member listing and no sync job are needed for the bot. The website does not
# see Discord roles; it only counts roles given on the site.
LINKS_KEY = "role_discord_links"


def parse_links(raw) -> dict:
    out = {"enabled": False, "links": {}}
    if not raw:
        return out
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return out
    if not isinstance(data, dict):
        return out
    out["enabled"] = data.get("enabled") is True
    links = data.get("links")
    if isinstance(links, dict):
        for rid, did in links.items():
            if str(rid).isdigit() and did and str(did).isdigit():
                out["links"][str(int(rid))] = str(did)
    return out


def dump_links(doc: Mapping) -> str:
    return json.dumps({"enabled": bool(doc.get("enabled")),
                       "links": {str(k): str(v) for k, v in (doc.get("links") or {}).items() if v}},
                      sort_keys=True)


def load_links(s, group_id: int) -> dict:
    from db.models import GroupConfiguration

    row = (s.query(GroupConfiguration)
           .filter(GroupConfiguration.group_id == group_id,
                   GroupConfiguration.config_key == LINKS_KEY)
           .first())
    if row is None:
        return parse_links(None)
    return parse_links(getattr(row, "long_value", None) or row.config_value)


def save_links(s, group_id: int, doc: Mapping) -> None:
    from db.models import GroupConfiguration

    row = (s.query(GroupConfiguration)
           .filter(GroupConfiguration.group_id == group_id,
                   GroupConfiguration.config_key == LINKS_KEY)
           .first())
    if row is None:
        row = GroupConfiguration(group_id=group_id, config_key=LINKS_KEY)
        s.add(row)
    # Always long_value: 25 roles' worth of snowflakes overflows 255 chars.
    row.config_value = ""
    row.long_value = dump_links(doc)
    s.flush()


def _legacy_authed_ids(s, group_id: int) -> set:
    from db.models import GroupConfiguration

    row = (s.query(GroupConfiguration)
           .filter(GroupConfiguration.group_id == group_id,
                   GroupConfiguration.config_key == "authed_users")
           .first())
    raw = (row.config_value or getattr(row, "long_value", None)) if row is not None else None
    if not raw:
        return set()
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return set()
    if isinstance(data, (int, str)):
        data = [data]
    return {str(v) for v in data if v} if isinstance(data, list) else set()


def bot_permissions(s, group_id: int, discord_id, discord_role_ids: Iterable = ()) -> frozenset[str]:
    """What a Discord account may do in the group through the bot.

    The owner and anyone on the legacy ``authed_users`` list (the Admin role's
    bot-side mirror) hold everything. Otherwise: the roles they hold, matched by
    their website account or, for someone added by Discord ID who never signed
    in, by the Discord ID (the bot honours pending rows; the website doesn't),
    plus any site role linked to a Discord role they hold, when the group has
    linking on. Discord's own Administrator permission is the caller's check.
    """
    from sqlalchemy import or_

    from db.models import GroupRole, GroupRoleMember, User

    if discord_id is None or str(discord_id).strip() == "":
        return frozenset()
    did = str(discord_id).strip()
    if did in _legacy_authed_ids(s, group_id):
        return ALL_PERMISSIONS
    user = s.query(User).filter(User.discord_id == did).first()
    owner = _owner_user_id(s, group_id)
    if user is not None and owner is not None and int(user.user_id) == owner:
        return ALL_PERMISSIONS

    conds = [GroupRoleMember.discord_id == did]
    if user is not None:
        conds.append(GroupRoleMember.user_id == int(user.user_id))
    roles = (s.query(GroupRole)
             .join(GroupRoleMember, GroupRoleMember.role_id == GroupRole.id)
             .filter(GroupRoleMember.group_id == group_id, or_(*conds))
             .all())
    perms = set(union_permissions(roles))

    held = {str(r) for r in (discord_role_ids or ()) if r}
    if held:
        doc = load_links(s, group_id)
        if doc["enabled"]:
            linked = [int(rid) for rid, did_role in doc["links"].items() if did_role in held]
            if linked:
                rows = (s.query(GroupRole)
                        .filter(GroupRole.group_id == group_id, GroupRole.id.in_(linked))
                        .all())
                perms |= union_permissions(rows)
    return frozenset(perms)
