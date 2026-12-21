"""Clan roles in event servers (services/event_servers.py), kept by the webhook bot.

An event server (the DropTracker Invitational is the first) hosts several clans.
Each participating clan gets two roles there, beside the roster role the core
bot already keeps (services/event_team_discord_bot.py, named "{Clan} - Roster"
in an event server, and the one that opens the clan's team channel):

* **"{Clan}"**, the base role: everyone in the clan on DropTracker with a linked
  Discord, everyone on the clan's event roster, and the clan's staff.
* **"{Clan} - Staff"**: the clan's owner, admins and event managers on the site.
* **"Clan Staff"**: one role for every clan's staff together, to ping them all.

Each Staff role also sees its own clan's team channels (text and voice), even
when nobody on staff is rostered, and every Staff role plus Event Staff sees the
server's #clan-staff channel (``event_servers.channels["clan_staff"]``), as
does "Clan Staff". Those
overwrites are only ever added to, never taken away.

Only the roster role is shown separately in the member list (hoisted, set here
on the core bot's role); the base and staff roles are not.

Who gets what comes from the database alone, so nobody presses a button. The
webhook bot runs it, because it is the one application with the privileged
GUILD_MEMBERS intent: it hears a member join and can list the server's members.
A pass runs when someone joins, when the wanted set changes (a clan approved,
a member added on the site) and every few minutes regardless.

The roles are the bot's: anyone holding one who should not is stripped of it on
the next pass, so a hand-given clan role does not stick. Removals per pass are
capped, as in services/discord_roles.py, so a bad read can't strip a server.

Role ids are remembered in Redis per guild and clan. If that is lost, a role is
found again by its exact name (never one of the core bot's roster roles), so a
flushed cache does not create duplicates. A clan rename renames its roles.

Like services/discord_roles.py this imports neither ``interactions`` nor
``web_api``: the HTTP client is duck-typed and the planning is pure.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple

STAFF_SUFFIX = " - Staff"
#: One role held by every clan's staff, so they can be pinged together.
ALL_STAFF_KEY = "all:staff"
ALL_STAFF_NAME = "Clan Staff"
#: The core bot's per-team role in an event server (see team_role_name()).
ROSTER_SUFFIX = " - Roster"
REASON = "DropTracker event server clan roles"
ROLE_MAP_KEY = "evsrv:clanroles:{}"  # hash: "{group_id}:base|staff" -> role id
#: Events whose clans hold roles: running, or set up and not started yet.
LIVE_EVENT_STATUSES = ("draft", "active")
#: The global "group" is not a clan.
GLOBAL_GROUP_ID = 2
MAX_REMOVALS_PER_PASS = 200
#: Group-role permission that makes someone a clan's event manager.
EVENTS_MANAGE = "events.manage"


@dataclass
class ClanWant:
    group_id: int
    name: str
    color: int = 0
    base: Set[str] = field(default_factory=set)
    staff: Set[str] = field(default_factory=set)


def team_role_name(team_name: str, in_event_server: bool) -> str:
    """The core bot's roster-role name. In an event server it carries a suffix,
    so it never shares a name with the clan's base role."""
    name = (team_name or "").strip()
    if in_event_server:
        return (name[: 100 - len(ROSTER_SUFFIX)] + ROSTER_SUFFIX)
    return name[:100]


def role_names(clan_name: str) -> Tuple[str, str]:
    """(base, staff) role names for a clan."""
    name = (clan_name or "").strip() or "Clan"
    return name[:100], name[: 100 - len(STAFF_SUFFIX)] + STAFF_SUFFIX


def event_server_guild_ids(session) -> Set[str]:
    from db.models.event_server import EventServer

    return {str(g) for (g,) in session.query(EventServer.guild_id).all()}


# --------------------------------------------------------------------------- #
# Who should hold what (database)
# --------------------------------------------------------------------------- #
def _discord_ids_for_users(session, user_ids: Iterable[int]) -> Set[str]:
    from db.models import User

    ids = {int(u) for u in user_ids if u is not None}
    if not ids:
        return set()
    rows = session.query(User.discord_id).filter(User.user_id.in_(sorted(ids))).all()
    return {str(d) for (d,) in rows if d}


def _discord_ids_for_players(session, player_ids: Iterable[int]) -> Set[str]:
    from db.models import Player, User

    ids = sorted({int(p) for p in player_ids if p is not None})
    if not ids:
        return set()
    out: Set[str] = set()
    for i in range(0, len(ids), 1000):
        rows = (session.query(User.discord_id)
                .join(Player, Player.user_id == User.user_id)
                .filter(Player.player_id.in_(ids[i:i + 1000]), User.discord_id.isnot(None))
                .distinct().all())
        out |= {str(d) for (d,) in rows if d}
    return out


def clan_staff_discord_ids(session, group_id: int) -> Set[str]:
    """The clan's owner and admins (group_admins) and everyone holding a group
    role with events.manage (the Admin role holds every permission). Site staff
    are not clan staff. Discord server managers of the clan's own server count
    as admins on the site, but only per signed-in session, so not here."""
    from db import group_roles as gr
    from db.models import GroupAdmin, GroupRole, GroupRoleMember

    user_ids = {uid for (uid,) in session.query(GroupAdmin.user_id)
                .filter(GroupAdmin.group_id == group_id).all()}
    direct: Set[str] = set()
    rows = (session.query(GroupRoleMember.user_id, GroupRoleMember.discord_id, GroupRole)
            .join(GroupRole, GroupRole.id == GroupRoleMember.role_id)
            .filter(GroupRoleMember.group_id == group_id).all())
    for uid, did, role in rows:
        if EVENTS_MANAGE not in gr.role_permissions(role):
            continue
        if uid is not None:
            user_ids.add(uid)
        elif did:
            direct.add(str(did))  # added by Discord id, not signed in yet
    return _discord_ids_for_users(session, user_ids) | direct


def clan_member_discord_ids(session, group_id: int) -> Set[str]:
    from db.models.associations import user_group_association as uga

    pids = [p for (p,) in session.query(uga.c.player_id)
            .filter(uga.c.group_id == group_id, uga.c.player_id.isnot(None))
            .distinct().all()]
    return _discord_ids_for_players(session, pids)


def load_wants(session) -> Dict[str, Dict[int, ClanWant]]:
    """{guild_id: {group_id: ClanWant}} for every event server with a live event."""
    from db.models import Event, EventGroup, EventTeam, EventTeamMember, Group
    from services.event_team_discord import effective_team_color, team_icon_index
    from services.event_team_discord_bot import _parse_color

    out: Dict[str, Dict[int, ClanWant]] = {}
    for guild_id in sorted(event_server_guild_ids(session)):
        events = (session.query(Event)
                  .filter(Event.discord_guild_id == guild_id,
                          Event.status.in_(LIVE_EVENT_STATUSES))
                  .order_by(Event.id.asc()).all())
        clans: Dict[int, ClanWant] = {}
        for ev in events:
            gids = {gid for (gid,) in session.query(EventGroup.group_id)
                    .filter(EventGroup.event_id == ev.id, EventGroup.status == "accepted").all()}
            if ev.group_id:
                gids.add(int(ev.group_id))
            gids.discard(GLOBAL_GROUP_ID)
            for gid in sorted(gids):
                want = clans.get(gid)
                if want is None:
                    group = session.query(Group).filter(Group.group_id == gid).first()
                    if group is None:
                        continue
                    want = clans[gid] = ClanWant(gid, (group.group_name or f"Clan {gid}").strip())
                    want.staff = clan_staff_discord_ids(session, gid)
                    want.base = clan_member_discord_ids(session, gid) | want.staff
                teams = (session.query(EventTeam)
                         .filter(EventTeam.event_id == ev.id, EventTeam.group_id == gid).all())
                for team in teams:
                    if not want.color:
                        want.color = _parse_color(effective_team_color(
                            getattr(team, "color", None), team_icon_index(session, ev.id, team.id)))
                    pids = [p for (p,) in session.query(EventTeamMember.player_id)
                            .filter(EventTeamMember.team_id == team.id).all()]
                    want.base |= _discord_ids_for_players(session, pids)
        out[guild_id] = clans
    return out


def roster_role_ids(session, guild_id: str) -> Dict[str, str]:
    """The core bot's roster roles in this guild, ``{role_id: team name}``:
    never adopted by name, never taken from anyone here."""
    from db.models import EventTeam, EventTeamDiscord

    rows = (session.query(EventTeamDiscord.role_id, EventTeam.name)
            .join(EventTeam, EventTeam.id == EventTeamDiscord.team_id)
            .filter(EventTeamDiscord.guild_id == str(guild_id),
                    EventTeamDiscord.role_id.isnot(None)).all())
    return {str(r): (n or "") for r, n in rows}


def wake_absentees(session, redis_conn, guild_id: str, discord_id: str) -> int:
    """Someone joined an event server: if the core bot is waiting to hand them a
    roster role (they weren't in the server when it tried), clear the wait and
    flag the row, so its next pass gives the role instead of hours later."""
    from db.models import EventTeamDiscord
    from services.event_team_discord_bot import _absent_key

    rows = [rid for (rid,) in session.query(EventTeamDiscord.id)
            .filter(EventTeamDiscord.guild_id == str(guild_id),
                    EventTeamDiscord.sync_status != "delete_pending").all()]
    woken = []
    for rid in rows:
        try:
            if redis_conn.hdel(_absent_key(rid), str(discord_id)):
                woken.append(rid)
        except Exception:
            continue
    if woken:
        (session.query(EventTeamDiscord)
         .filter(EventTeamDiscord.id.in_(woken))
         .update({EventTeamDiscord.members_dirty: True}, synchronize_session=False))
        session.commit()
    return len(woken)


@dataclass
class ChannelAccess:
    """Channels the clan Staff roles must see in one event server."""
    #: #clan-staff (event_servers.channels["clan_staff"]), or None.
    staff_channel_id: Optional[str] = None
    #: The server's Event Staff role, also let into #clan-staff.
    event_staff_role_id: Optional[str] = None
    #: {group_id: [(channel_id, "text" | "voice")]}: each clan's team channels.
    team_channels: Dict[int, List[Tuple[str, str]]] = field(default_factory=dict)


def load_channel_access(session, guild_id: str) -> ChannelAccess:
    from db.models import EventTeam, EventTeamDiscord
    from db.models.event_server import EventServer
    from services.event_servers import parse_channels

    server = session.get(EventServer, str(guild_id))
    access = ChannelAccess()
    if server is not None:
        access.staff_channel_id = parse_channels(server.channels).get("clan_staff")
        access.event_staff_role_id = str(server.staff_role_id) if server.staff_role_id else None
    rows = (session.query(EventTeamDiscord.channel_id, EventTeamDiscord.channel_kind,
                          EventTeamDiscord.voice_channel_id, EventTeam.group_id)
            .join(EventTeam, EventTeam.id == EventTeamDiscord.team_id)
            .filter(EventTeamDiscord.guild_id == str(guild_id),
                    EventTeamDiscord.sync_status != "delete_pending",
                    EventTeam.group_id.isnot(None)).all())
    for channel_id, kind, voice_id, gid in rows:
        chans = access.team_channels.setdefault(int(gid), [])
        if channel_id and kind == "text":  # a forum thread has no overwrites
            chans.append((str(channel_id), "text"))
        if voice_id:
            chans.append((str(voice_id), "voice"))
    return access


# --------------------------------------------------------------------------- #
# Planning (pure)
# --------------------------------------------------------------------------- #
VIEW_CHANNEL = 1 << 10
SEND_MESSAGES = 1 << 11
READ_MESSAGE_HISTORY = 1 << 16
CONNECT = 1 << 20
SPEAK = 1 << 21
TEXT_ALLOW = VIEW_CHANNEL | SEND_MESSAGES | READ_MESSAGE_HISTORY
VOICE_ALLOW = VIEW_CHANNEL | CONNECT | SPEAK
ROLE_OVERWRITE = 0


def plan_overwrites(access: ChannelAccess, role_map: Mapping[str, str],
                    channels: List[Mapping[str, Any]]) -> List[Tuple[str, str, int, int]]:
    """``[(channel_id, role_id, allow, deny)]`` overwrites to write so that every
    clan's Staff role sees its own team channels, and every Staff role plus
    Event Staff sees #clan-staff. Additive only: bits a server set on that
    overwrite are kept, and nothing is ever taken away."""
    by_id = {str(c["id"]): c for c in channels}
    wanted: Dict[Tuple[str, str], int] = {}

    def want(cid, rid, bits):
        if cid and rid and str(cid) in by_id:
            key = (str(cid), str(rid))
            wanted[key] = wanted.get(key, 0) | bits

    for gid, chans in access.team_channels.items():
        staff = role_map.get(f"{gid}:staff")
        for cid, kind in chans:
            want(cid, staff, VOICE_ALLOW if kind == "voice" else TEXT_ALLOW)
    if access.staff_channel_id:
        for key, rid in role_map.items():
            if key.endswith(":staff"):
                want(access.staff_channel_id, rid, TEXT_ALLOW)
        want(access.staff_channel_id, access.event_staff_role_id, TEXT_ALLOW)

    out = []
    for (cid, rid), bits in sorted(wanted.items()):
        current = next((o for o in by_id[cid].get("permission_overwrites") or []
                        if str(o.get("id")) == rid), None)
        allow = int(current.get("allow", 0)) if current else 0
        deny = int(current.get("deny", 0)) if current else 0
        if allow & bits == bits and not deny & bits:
            continue
        out.append((cid, rid, allow | bits, deny & ~bits))
    return out
@dataclass
class RoleAction:
    kind: str  # "create" | "rename" | "keep"
    key: str  # "{group_id}:base|staff"
    name: str
    role_id: Optional[str] = None
    color: int = 0


def plan_roles(wants: Mapping[int, ClanWant], roles: List[Mapping[str, Any]],
               role_map: Mapping[str, str], reserved: Set[str]) -> List[RoleAction]:
    """Match every wanted role to a guild role (remembered id, else exact name
    among roles nobody else claims), or plan its creation."""
    by_id = {str(r["id"]): r for r in roles}
    claimed = set(reserved)
    actions: List[RoleAction] = []
    wanted = []
    for gid in sorted(wants):
        base, staff = role_names(wants[gid].name)
        wanted.append((f"{gid}:base", base, wants[gid].color))
        wanted.append((f"{gid}:staff", staff, 0))
    if wants:
        wanted.append((ALL_STAFF_KEY, ALL_STAFF_NAME, 0))
    resolved: Dict[str, Optional[str]] = {}
    for key, _name, _c in wanted:  # ids first, so a name never steals a recorded role
        rid = str(role_map.get(key) or "")
        if rid and rid in by_id and rid not in claimed and not by_id[rid].get("managed"):
            resolved[key] = rid
            claimed.add(rid)
    for key, name, _c in wanted:
        if key in resolved:
            continue
        match = next((str(r["id"]) for r in roles
                      if r.get("name") == name and str(r["id"]) not in claimed
                      and not r.get("managed")), None)
        resolved[key] = match
        if match:
            claimed.add(match)
    for key, name, color in wanted:
        rid = resolved.get(key)
        if rid is None:
            actions.append(RoleAction("create", key, name, None, color))
        elif by_id[rid].get("name") != name:
            actions.append(RoleAction("rename", key, name, rid, color))
        else:
            actions.append(RoleAction("keep", key, name, rid, color))
    return actions


@dataclass
class MemberPlan:
    adds: List[Tuple[str, str]] = field(default_factory=list)  # (discord id, role id)
    removes: List[Tuple[str, str]] = field(default_factory=list)
    held_back: int = 0


def plan_members(wants: Mapping[int, ClanWant], role_map: Mapping[str, str],
                 members: Iterable[Mapping[str, Any]],
                 managed_role_ids: Set[str],
                 max_removals: int = MAX_REMOVALS_PER_PASS) -> MemberPlan:
    """Diff every member's roles against what they're owed. Only roles in
    ``managed_role_ids`` are ever removed."""
    owed: Dict[str, Set[str]] = {}
    for gid, want in wants.items():
        base_id = role_map.get(f"{gid}:base")
        staff_id = role_map.get(f"{gid}:staff")
        if base_id:
            for d in want.base:
                owed.setdefault(str(d), set()).add(str(base_id))
        if staff_id:
            for d in want.staff:
                owed.setdefault(str(d), set()).add(str(staff_id))
    all_staff_id = role_map.get(ALL_STAFF_KEY)
    if all_staff_id:
        for want in wants.values():
            for d in want.staff:
                owed.setdefault(str(d), set()).add(str(all_staff_id))
    plan = MemberPlan()
    for m in members:
        user = m.get("user") or {}
        uid = str(user.get("id") or "")
        if not uid or user.get("bot"):
            continue
        have = {str(r) for r in (m.get("roles") or [])}
        want = owed.get(uid, set())
        plan.adds += [(uid, r) for r in sorted(want - have)]
        plan.removes += [(uid, r) for r in sorted((have & managed_role_ids) - want)]
    if len(plan.removes) > max_removals:
        plan.held_back = len(plan.removes) - max_removals
        plan.removes = plan.removes[:max_removals]
    return plan


# --------------------------------------------------------------------------- #
# Discord side (duck-typed interactions HTTPClient)
# --------------------------------------------------------------------------- #
def load_role_map(redis_conn, guild_id: str) -> Dict[str, str]:
    try:
        raw = redis_conn.hgetall(ROLE_MAP_KEY.format(guild_id)) or {}
    except Exception:
        return {}
    out = {}
    for k, v in raw.items():
        k = k.decode() if isinstance(k, bytes) else str(k)
        v = v.decode() if isinstance(v, bytes) else str(v)
        out[k] = v
    return out


def save_role_map(redis_conn, guild_id: str, role_map: Mapping[str, str]) -> None:
    try:
        if role_map:
            redis_conn.hset(ROLE_MAP_KEY.format(guild_id), mapping=dict(role_map))
    except Exception as exc:
        print(f"[evsrv-roles] role map save failed: {exc}")


async def apply_roles(http, guild_id: str, actions: List[RoleAction],
                      role_map: Dict[str, str]) -> Dict[str, int]:
    """Create / rename roles; writes ids into ``role_map``. Never Role.edit():
    a raw PATCH of the name only (see core-bot-interactions-lib)."""
    stats = {"created": 0, "renamed": 0, "errors": 0}
    for a in actions:
        try:
            if a.kind == "create":
                role = await http.create_guild_role(
                    guild_id,
                    {"name": a.name, "permissions": "0", "color": int(a.color or 0),
                     "mentionable": True, "hoist": False},
                    reason=REASON)
                role_map[a.key] = str(role["id"])
                stats["created"] += 1
            else:
                role_map[a.key] = str(a.role_id)
                if a.kind == "rename":
                    await http.modify_guild_role(guild_id, a.role_id, {"name": a.name}, reason=REASON)
                    stats["renamed"] += 1
        except Exception as exc:
            stats["errors"] += 1
            print(f"[evsrv-roles] {a.kind} {a.name!r} in {guild_id} failed: {exc}")
    return stats


async def apply_members(http, guild_id: str, plan: MemberPlan, op_limit: int = 400,
                        pause: float = 0.2) -> Dict[str, int]:
    """Additions first, so a pass cut short has granted what people are owed."""
    stats = {"added": 0, "removed": 0, "errors": 0, "deferred": 0, "held_back": plan.held_back}
    ops = [("add", d, r) for d, r in plan.adds] + [("remove", d, r) for d, r in plan.removes]
    for i, (action, uid, rid) in enumerate(ops):
        if i >= op_limit:
            stats["deferred"] = len(ops) - i
            break
        try:
            if action == "add":
                await http.add_guild_member_role(guild_id, uid, rid, reason=REASON)
                stats["added"] += 1
            else:
                await http.remove_guild_member_role(guild_id, uid, rid, reason=REASON)
                stats["removed"] += 1
        except Exception as exc:
            stats["errors"] += 1
            print(f"[evsrv-roles] {action} {rid} for {uid} failed: {exc}")
        if pause:
            await asyncio.sleep(pause)
    return stats


def roster_role_fixes(roles: List[Mapping[str, Any]],
                      reserved: Mapping[str, str]) -> List[Tuple[str, Dict[str, Any]]]:
    """``[(role_id, patch)]`` for roster roles (the core bot's) that are not
    yet shown separately in the member list, or not yet named "{Team} - Roster"
    (roles made before event servers named them so)."""
    out = []
    for r in roles:
        rid = str(r["id"])
        if rid not in reserved or r.get("managed"):
            continue
        patch: Dict[str, Any] = {}
        if not r.get("hoist"):
            patch["hoist"] = True
        name = team_role_name(reserved[rid], True) if reserved[rid] else None
        if name and r.get("name") != name:
            patch["name"] = name
        if patch:
            out.append((rid, patch))
    return out


async def sync_guild(http, redis_conn, guild_id: str, wants: Mapping[int, ClanWant],
                     reserved: Mapping[str, str], fetch_members,
                     access: Optional[ChannelAccess] = None) -> Dict[str, int]:
    """One full pass for one guild: roles, channel access, then members."""
    roles = await http.get_roles(guild_id)
    role_map = load_role_map(redis_conn, guild_id)
    actions = plan_roles(wants, roles, role_map, set(reserved))
    stats = await apply_roles(http, guild_id, actions, role_map)
    # Rostered players are listed apart in the member list, under their clan's
    # roster role. The base and staff roles are not, so a clan's admins and
    # members sit together. A raw PATCH of hoist only (never Role.edit).
    stats["roster_fixed"] = 0
    for rid, patch in roster_role_fixes(roles, reserved):
        try:
            await http.modify_guild_role(guild_id, rid, patch, reason=REASON)
            stats["roster_fixed"] += 1
        except Exception as exc:
            stats["errors"] += 1
            print(f"[evsrv-roles] roster role {rid} in {guild_id} failed: {exc}")
    save_role_map(redis_conn, guild_id, role_map)
    stats["overwrites"] = 0
    if access is not None:
        channels = await http.get_guild_channels(guild_id)
        for cid, rid, allow, deny in plan_overwrites(access, role_map, channels):
            try:
                await http.edit_channel_permission(cid, rid, ROLE_OVERWRITE, allow=allow,
                                                   deny=deny, reason=REASON)
                stats["overwrites"] += 1
            except Exception as exc:
                stats["errors"] += 1
                print(f"[evsrv-roles] overwrite {rid} on {cid} failed: {exc}")
    members = await fetch_members(http, guild_id)
    # Every clan role this guild has ever had (clans that left the event too),
    # minus the core bot's roster roles, which are never ours to take away.
    managed = {str(v) for v in role_map.values()} - set(reserved)
    plan = plan_members(wants, role_map, members, managed)
    member_stats = await apply_members(http, guild_id, plan)
    member_stats["errors"] += stats.pop("errors", 0)  # keep the role step's failures
    stats.update(member_stats)
    return stats


def wants_signature(wants: Mapping[str, Mapping[int, ClanWant]]) -> str:
    """Stable fingerprint, so a pass can be skipped when nothing changed."""
    return json.dumps({g: {str(k): [v.name, v.color, sorted(v.base), sorted(v.staff)]
                           for k, v in sorted(c.items())}
                       for g, c in sorted(wants.items())}, sort_keys=True)


def access_signature(access: Mapping[str, ChannelAccess]) -> str:
    return json.dumps({g: [a.staff_channel_id, a.event_staff_role_id,
                           {str(k): sorted(v) for k, v in sorted(a.team_channels.items())}]
                       for g, a in sorted(access.items())}, sort_keys=True)
