"""Which clans are connected to GuildTracker (dev-tracker #47, t502).

Nobody pastes anything: every few minutes :func:`sync_links` asks GuildTracker
which Discord servers have connected DropTracker (``GET /guilds``) and maps
each one to the DropTracker group(s) whose ``Group.guild_id`` is that server
(string compare: ``guild_id`` is a String column).

* **Several clans can share a server (D3).** All of them are "connected".
  Exactly one of them is the *names clan* (``names_source``): the one whose
  accounts become members' Discord names. It defaults to the lowest group id
  the first time a server is seen, and admins move it in the clan settings
  (t508) through :func:`set_names_clan`, the only writer, which takes a row
  lock over the server's links so two admins cannot both end up holding it.
* **Disconnected** = the server is no longer in the list, or answers 404.
  Name pushes and voice awards stop for its clans; history is kept.
* A server that maps to no group is ignored (logged once per process).
* Everything a clan does with the link is also behind the
  ``guildtracker_link`` feature flag (:func:`link_enabled`).

The decision part (:func:`plan_links`) is pure so the unit tests can run it
without a database.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable, Optional

log = logging.getLogger("guildtracker.link")

FLAG = "guildtracker_link"
SCOPE_NAMES_READ = "ign.read"
SCOPE_NAMES_WRITE = "ign.write"
SCOPE_VOICE = "voice.read"

_unmapped_logged: set = set()


# --------------------------------------------------------------------------- #
# Pure planning
# --------------------------------------------------------------------------- #
@dataclass
class LinkRow:
    """What we know about one group's link (a plain copy of the DB row)."""
    group_id: int
    guild_id: str
    connected: bool = False
    names_source: bool = False
    scopes: str = ""


@dataclass
class LinkPlan:
    # group_id -> fields to write on its link (insert if new)
    upserts: dict = field(default_factory=dict)
    disconnect: list = field(default_factory=list)       # group ids
    newly_connected: list = field(default_factory=list)  # group ids (full name sync)
    unmapped_guilds: list = field(default_factory=list)
    # group_id -> is the server's nickname feature on? Absent = not told.
    names_enabled: dict = field(default_factory=dict)


def _norm_guild(value) -> Optional[str]:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def _parse_dt(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        s = str(value).rstrip("Z")
        return datetime.fromisoformat(s.split("+")[0])
    except ValueError:
        return None


def plan_links(remote: Iterable[dict], groups_by_guild: dict, existing: Iterable[LinkRow],
               now: datetime) -> LinkPlan:
    """Work out what to write.

    ``remote``: GuildTracker's ``/guilds`` rows. ``groups_by_guild``: guild id
    (str) -> group ids whose ``Group.guild_id`` is that server. ``existing``:
    current link rows.
    """
    plan = LinkPlan()
    existing = {int(r.group_id): r for r in existing}
    seen_groups: set = set()

    for g in remote:
        gid = _norm_guild(g.get("id"))
        if gid is None:
            continue
        group_ids = sorted({int(x) for x in groups_by_guild.get(gid, ())})
        if not group_ids:
            plan.unmapped_guilds.append(gid)
            continue
        scopes = ",".join(sorted({str(s) for s in (g.get("scopes") or [])}))
        # D3: keep an existing names clan on this server if it is still one of
        # the server's groups; otherwise the lowest group id.
        holders = [x for x in group_ids if existing.get(x) and existing[x].names_source
                   and existing[x].guild_id == gid]
        names_clan = holders[0] if holders else group_ids[0]
        for group_id in group_ids:
            seen_groups.add(group_id)
            row = existing.get(group_id)
            fields = {
                "guild_id": gid,
                "connected": True,
                "scopes": scopes,
                "connected_at": _parse_dt(g.get("connected_at")),
                "bot_present": bool(g.get("bot_present")),
                "last_seen_at": now,
                "last_error": None,
                "names_source": group_id == names_clan,
                "disconnected_at": None,
            }
            plan.upserts[group_id] = fields
            if isinstance(g.get("names_enabled"), bool):
                plan.names_enabled[group_id] = g["names_enabled"]
            if row is None or not row.connected or row.guild_id != gid:
                plan.newly_connected.append(group_id)

    for group_id, row in existing.items():
        if group_id not in seen_groups and row.connected:
            plan.disconnect.append(group_id)
    return plan


def has_scope(scopes: str, scope: str) -> bool:
    return scope in {s.strip() for s in (scopes or "").split(",")}


# --------------------------------------------------------------------------- #
# Flag
# --------------------------------------------------------------------------- #
def link_enabled(group_id: int, *, user_id: Optional[int] = None, is_staff: bool = False,
                 session=None) -> bool:
    try:
        from services import feature_flags

        return feature_flags.is_enabled(FLAG, user_id=user_id, group_ids=[int(group_id)],
                                        is_staff=is_staff, session=session)
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# DB
# --------------------------------------------------------------------------- #
def groups_by_guild(session, guild_ids: Iterable[str]) -> dict:
    from sqlalchemy import bindparam, text

    ids = sorted({g for g in (_norm_guild(x) for x in guild_ids) if g})
    out: dict = {}
    if not ids:
        return out
    stmt = text("SELECT group_id, guild_id FROM `groups` WHERE TRIM(guild_id) IN :ids") \
        .bindparams(bindparam("ids", expanding=True))
    for i in range(0, len(ids), 500):
        for group_id, guild_id in session.execute(stmt, {"ids": ids[i:i + 500]}).fetchall():
            g = _norm_guild(guild_id)
            if g:
                out.setdefault(g, []).append(int(group_id))
    return out


def apply_plan(session, plan: LinkPlan, now: datetime) -> None:
    from db.models.guildtracker import GuildTrackerLink

    for group_id, fields in plan.upserts.items():
        row = session.get(GuildTrackerLink, group_id)
        if row is None:
            row = GuildTrackerLink(group_id=group_id, created_at=now)
            session.add(row)
        for k, v in fields.items():
            if k == "connected_at" and v is None and row.connected_at is not None:
                continue
            setattr(row, k, v)
        if group_id in plan.newly_connected:
            row.resync_requested_at = now
            row.names_off_at = None
        names_on = plan.names_enabled.get(group_id)
        if names_on is False and row.names_off_at is None:
            row.names_off_at = now
        elif names_on is True and row.names_off_at is not None:
            # Switched back on: push everything now, not at the next probe.
            row.names_off_at = None
            row.resync_requested_at = now
    for group_id in plan.disconnect:
        mark_disconnected(session, group_id, now)


def mark_disconnected(session, group_id: int, now: Optional[datetime] = None,
                      error: Optional[str] = None) -> None:
    from db.models.guildtracker import GuildTrackerLink

    row = session.get(GuildTrackerLink, int(group_id))
    if row is None or not row.connected:
        return
    row.connected = False
    row.disconnected_at = now or datetime.utcnow()
    if error:
        row.last_error = error[:300]
    log.info("guildtracker: group %s disconnected", group_id)


def mark_guild_disconnected(session, guild_id: str, now: Optional[datetime] = None) -> list:
    """A 404 from a guild path: every clan on that server is disconnected."""
    from db.models.guildtracker import GuildTrackerLink

    rows = session.query(GuildTrackerLink).filter(GuildTrackerLink.guild_id == str(guild_id),
                                                  GuildTrackerLink.connected.is_(True)).all()
    for row in rows:
        mark_disconnected(session, row.group_id, now)
    return [r.group_id for r in rows]


def sync_links(session, client=None, now: Optional[datetime] = None) -> LinkPlan:
    """One pass: GET /guilds -> link rows. Caller commits."""
    from db.models.guildtracker import GuildTrackerLink
    from utils import guildtracker as gt

    now = now or datetime.utcnow()
    client = client or gt.client()
    remote = client.guilds()
    mapping = groups_by_guild(session, [g.get("id") for g in remote])
    existing = [LinkRow(r.group_id, r.guild_id, bool(r.connected), bool(r.names_source), r.scopes or "")
                for r in session.query(GuildTrackerLink).all()]
    plan = plan_links(remote, mapping, existing, now)
    for gid in plan.unmapped_guilds:
        if gid not in _unmapped_logged:
            _unmapped_logged.add(gid)
            log.info("guildtracker: server %s connected but no clan uses it", gid)
    apply_plan(session, plan, now)
    return plan


CHECK_KEY = "gt:links:check"


def request_link_check(r=None) -> None:
    """Someone is looking at a "not connected" card: have the worker look for
    new connections on its next pass instead of within five minutes. One
    Redis write, never raises."""
    try:
        if r is None:
            from utils.redis import redis_client

            r = getattr(redis_client, "client", None)
        if r is not None:
            r.set(CHECK_KEY, "1", ex=300)
    except Exception:
        pass


def take_link_check(r=None) -> bool:
    try:
        if r is None:
            from utils.redis import redis_client

            r = getattr(redis_client, "client", None)
        return bool(r is not None and r.delete(CHECK_KEY))
    except Exception:
        return False


def set_names_clan(session, group_id: int) -> Optional[int]:
    """Make ``group_id`` its server's names clan (D3). Returns the group that
    lost it (None if nobody had it). The one writer of ``names_source``: a
    row lock over every link on the server makes it one-per-server even when
    two admins click at once. Caller commits."""
    from db.models.guildtracker import GuildTrackerLink

    me = session.query(GuildTrackerLink).filter(GuildTrackerLink.group_id == int(group_id)) \
        .with_for_update().first()
    if me is None:
        raise LookupError("not linked")
    rows = session.query(GuildTrackerLink).filter(GuildTrackerLink.guild_id == me.guild_id) \
        .order_by(GuildTrackerLink.group_id).with_for_update().all()
    previous = None
    for row in rows:
        if row.group_id != me.group_id and row.names_source:
            previous = row.group_id
            row.names_source = False
    if not me.names_source:
        me.names_source = True
        me.resync_requested_at = datetime.utcnow()
    return previous


def names_clan_for_guild(session, guild_id: str) -> Optional[int]:
    from db.models.guildtracker import GuildTrackerLink

    row = session.query(GuildTrackerLink.group_id).filter(
        GuildTrackerLink.guild_id == str(guild_id), GuildTrackerLink.names_source.is_(True),
    ).order_by(GuildTrackerLink.group_id).first()
    return int(row[0]) if row else None


def links_for_guild(session, guild_id: str, *, connected_only: bool = True) -> list:
    from db.models.guildtracker import GuildTrackerLink

    q = session.query(GuildTrackerLink).filter(GuildTrackerLink.guild_id == str(guild_id))
    if connected_only:
        q = q.filter(GuildTrackerLink.connected.is_(True))
    return q.order_by(GuildTrackerLink.group_id).all()


def get_link(session, group_id: int):
    from db.models.guildtracker import GuildTrackerLink

    return session.get(GuildTrackerLink, int(group_id))
