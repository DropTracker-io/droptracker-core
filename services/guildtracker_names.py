"""Members' Discord names from their clan accounts (dev-tracker #47 t505; D2, D3, D5).

For each server's *names clan* only (D3), with names allowed (``ign.write``),
GuildTracker's name for a Discord member is their main account in that clan
(db/main_accounts.py), and their alts are their other non-hidden accounts
there. Hidden accounts are never sent (D2). GuildTracker then sets the
nickname itself.

**Triggers.** Anything that can change what a member should be called marks
the member dirty (:func:`mark_user_dirty`: one Redis ZADD, never a call to
GuildTracker): RSN claim/unclaim, hide/unhide, a main pick. The worker in
``droptracker-player-updates`` waits a few seconds (debounce), recomputes the
member's mains and pushes only what changed. Membership changes from the WOM
sync and renames are picked up by the periodic sweep (mains recomputed for
linked clans every few minutes, names diffed against what we last sent). A new
connection, a names-clan move or the "Re-sync" button queue a full sync, and
every names clan gets a nightly full reconcile against GuildTracker's own list.

**Errors per code.** ``ign_off``: the server switched names off; pushes for it
pause until a reconcile finds them on. ``member_owned``: skip, record.
``name_taken``: record who holds it. ``blocked_name``: record. 404: the server
disconnected (t502).

D5: names members type into GuildTracker never touch DropTracker claims. The
reconcile only records, for the settings card, members whose own name there is
not one of their claimed accounts.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Optional

from sqlalchemy import bindparam, text

log = logging.getLogger("guildtracker.names")

DIRTY_KEY = "gt:names:dirty"
DEBOUNCE_SECONDS = 5
MAX_ALTS = 10          # GuildTracker refuses more
RESYNC_COOLDOWN_SECONDS = 600


# --------------------------------------------------------------------------- #
# Dirty queue (callable from anywhere: one Redis write, never raises)
# --------------------------------------------------------------------------- #
def _redis():
    try:
        from utils.redis import redis_client

        return getattr(redis_client, "client", None)
    except Exception:
        return None


def mark_user_dirty(user_id: int, r=None, now: Optional[float] = None) -> None:
    if user_id is None:
        return
    conn = r if r is not None else _redis()
    if conn is None:
        return
    try:
        conn.zadd(DIRTY_KEY, {str(int(user_id)): float(now if now is not None else time.time())})
    except Exception:
        pass


def pop_due_users(r=None, now: Optional[float] = None, limit: int = 200) -> list:
    """User ids whose last change is older than the debounce. Removed from the
    queue only if not touched again meanwhile (ZREM by score)."""
    conn = r if r is not None else _redis()
    if conn is None:
        return []
    now = time.time() if now is None else now
    try:
        due = conn.zrangebyscore(DIRTY_KEY, "-inf", now - DEBOUNCE_SECONDS, start=0, num=limit, withscores=True)
    except Exception:
        return []
    out = []
    for member, score in due:
        m = member.decode() if isinstance(member, bytes) else str(member)
        try:
            # Remove only if the score is unchanged (not re-marked since).
            if conn.zscore(DIRTY_KEY, m) == score:
                conn.zrem(DIRTY_KEY, m)
            out.append(int(m))
        except Exception:
            continue
    return out


def pending_count(r=None) -> int:
    conn = r if r is not None else _redis()
    try:
        return int(conn.zcard(DIRTY_KEY)) if conn is not None else 0
    except Exception:
        return 0


# --------------------------------------------------------------------------- #
# Pure: desired names and diffs
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Desired:
    ign: str
    alts: tuple


def norm_alts(alts: Iterable[str], ign: str) -> tuple:
    seen, out = {ign.casefold()}, []
    for a in alts:
        a = str(a).strip()
        if a and a.casefold() not in seen:
            seen.add(a.casefold())
            out.append(a)
    return tuple(out[:MAX_ALTS])


def same(desired: Desired, ign: Optional[str], alts: Iterable[str]) -> bool:
    if ign is None:
        return False
    return (desired.ign == ign
            and sorted(a.casefold() for a in desired.alts) == sorted(str(a).casefold() for a in (alts or [])))


def diff(desired: dict, remote: dict) -> tuple:
    """``desired``: discord id -> Desired. ``remote``: discord id -> GuildTracker
    row ({"ign", "alts", "source"}). Returns (puts, deletes): put every member
    whose name differs; delete names WE set for members who should have none.
    Names a member or staff set themselves are never deleted."""
    puts = [(uid, d) for uid, d in sorted(desired.items())
            if not same(d, (remote.get(uid) or {}).get("ign"), (remote.get(uid) or {}).get("alts"))]
    deletes = sorted(uid for uid, row in remote.items()
                     if uid not in desired and (row or {}).get("source") == "app")
    return puts, deletes


# --------------------------------------------------------------------------- #
# DB: who should be called what
# --------------------------------------------------------------------------- #
def _in(session, sql, ids, params=None):
    stmt = text(sql).bindparams(bindparam("ids", expanding=True))
    ids = list(ids)
    for i in range(0, len(ids), 500):
        yield from session.execute(stmt, {**(params or {}), "ids": ids[i:i + 500]}).fetchall()


def desired_for_group(session, group_id: int, user_ids: Optional[Iterable[int]] = None) -> dict:
    """discord id -> Desired for members of ``group_id`` (all, or these users)."""
    from db.main_accounts import compute

    if user_ids is None:
        user_ids = [int(r[0]) for r in session.execute(text(
            "SELECT DISTINCT p.user_id FROM user_group_association uga "
            "JOIN players p ON p.player_id = uga.player_id "
            "WHERE uga.group_id = :gid AND p.user_id IS NOT NULL"), {"gid": int(group_id)}).fetchall()]
    user_ids = sorted({int(u) for u in user_ids if u is not None})
    if not user_ids:
        return {}
    discord = {int(u): str(d).strip() for u, d in _in(
        session, "SELECT user_id, discord_id FROM users WHERE user_id IN :ids", user_ids) if d}
    plan = compute(session, user_ids, [group_id])
    pids = {p for (_u, _g), (_m, _a, accs) in plan.items() for p in accs}
    names = {int(p): n for p, n in _in(session, "SELECT player_id, player_name FROM players WHERE player_id IN :ids",
                                       sorted(pids))}
    out: dict = {}
    for (uid, gid), (main, alts, _accs) in plan.items():
        if main is None or uid not in discord or not names.get(main):
            continue
        ign = names[main]
        out[discord[uid]] = Desired(ign, norm_alts((names[a] for a in alts if names.get(a)), ign))
    return out


def claimed_names_by_discord(session, discord_ids: Iterable[str]) -> dict:
    """discord id -> casefolded names of every account that user has claimed."""
    ids = sorted({str(d) for d in discord_ids})
    users = {int(u): str(d) for u, d in _in(session, "SELECT user_id, discord_id FROM users WHERE discord_id IN :ids", ids)}
    out: dict = {d: set() for d in ids}
    for uid, name in _in(session, "SELECT user_id, player_name FROM players WHERE user_id IN :ids", sorted(users)):
        if name:
            out.setdefault(users[int(uid)], set()).add(str(name).casefold())
    return out


# --------------------------------------------------------------------------- #
# DB: issues + sent state
# --------------------------------------------------------------------------- #
def record_issue(session, group_id: int, discord_id: str, kind: str, detail: Optional[str] = None) -> None:
    from db.models.guildtracker import GuildTrackerNameIssue

    row = session.query(GuildTrackerNameIssue).filter_by(
        group_id=int(group_id), discord_user_id=str(discord_id), kind=kind).first()
    if row is None:
        session.add(GuildTrackerNameIssue(group_id=int(group_id), discord_user_id=str(discord_id), kind=kind,
                                          detail=(detail or "")[:255] or None))
    else:
        row.detail = (detail or "")[:255] or None
        row.updated_at = datetime.utcnow()


def clear_issues(session, group_id: int, discord_id: str, kinds: Iterable[str]) -> None:
    from db.models.guildtracker import GuildTrackerNameIssue

    session.query(GuildTrackerNameIssue).filter(
        GuildTrackerNameIssue.group_id == int(group_id),
        GuildTrackerNameIssue.discord_user_id == str(discord_id),
        GuildTrackerNameIssue.kind.in_(list(kinds)),
    ).delete(synchronize_session=False)


_PUSH_ISSUES = ("name_taken", "member_owned", "blocked_name")


def _save_state(session, group_id: int, discord_id: str, desired: Optional[Desired]) -> None:
    from db.models.guildtracker import GuildTrackerNameState

    row = session.get(GuildTrackerNameState, (int(group_id), str(discord_id)))
    if desired is None:
        if row is not None:
            session.delete(row)
        return
    if row is None:
        row = GuildTrackerNameState(group_id=int(group_id), discord_user_id=str(discord_id))
        session.add(row)
    row.ign, row.alts, row.pushed_at = desired.ign, json.dumps(list(desired.alts)), datetime.utcnow()


def sent_state(session, group_id: int) -> dict:
    from db.models.guildtracker import GuildTrackerNameState

    out = {}
    for r in session.query(GuildTrackerNameState).filter(GuildTrackerNameState.group_id == int(group_id)).all():
        try:
            alts = json.loads(r.alts or "[]")
        except ValueError:
            alts = []
        out[r.discord_user_id] = {"ign": r.ign, "alts": alts, "source": "app"}
    return out


# --------------------------------------------------------------------------- #
# Pushing
# --------------------------------------------------------------------------- #
class StopLink(Exception):
    """Stop working on this link for now (names off, disconnected, no scope)."""


def _push_one(session, client, link, discord_id: str, desired: Optional[Desired], stats: dict,
              retry: bool = False) -> None:
    from services.guildtracker_link import mark_guild_disconnected
    from utils import guildtracker as gt

    gid = int(link.group_id)
    try:
        if desired is None:
            client.delete_ign(link.guild_id, discord_id)
            stats["deleted"] += 1
        else:
            client.put_ign(link.guild_id, discord_id, desired.ign, list(desired.alts),
                           **({"retry": True} if retry else {}))
            stats["put"] += 1
        # A nickname that still can't be changed comes back as a fresh event.
        clear_issues(session, gid, discord_id, (*_PUSH_ISSUES, "nickname_failed") if retry or desired is None
                     else _PUSH_ISSUES)
        _save_state(session, gid, discord_id, desired)
        if link.names_off_at is not None:
            link.names_off_at = None
    except gt.NotConnected:
        mark_guild_disconnected(session, link.guild_id)
        raise StopLink("disconnected")
    except gt.MissingScope as exc:
        link.last_error = "Names are not allowed on this server."[:300]
        raise StopLink(str(exc))
    except gt.GuildTrackerError as exc:
        code = exc.code
        if code == "ign_off":
            if link.names_off_at is None:
                link.names_off_at = datetime.utcnow()
            raise StopLink("names off")
        if code == "member_owned":
            record_issue(session, gid, discord_id, "member_owned")
            stats["skipped"] += 1
            return
        if code == "blocked_name":
            record_issue(session, gid, discord_id, "blocked_name", desired.ign if desired else None)
            stats["skipped"] += 1
            return
        if code == "name_taken":
            holder = None
            try:
                names = [desired.ign, *desired.alts] if desired else []
                matches = client.lookup_igns(link.guild_id, names) if names else {}
                holder = next((f"{n} (held by {u})" for n, u in matches.items() if u != str(discord_id)), None)
            except gt.GuildTrackerError:
                pass
            record_issue(session, gid, discord_id, "name_taken", holder or (desired.ign if desired else None))
            stats["skipped"] += 1
            return
        if exc.status and exc.status < 500 and exc.status != 429:
            # 400 and the like: this member's names were refused (too long,
            # too many). Note it on the link and carry on with the others.
            link.last_error = f"{discord_id}: {exc.message}"[:300]
            stats["skipped"] += 1
            return
        raise   # outage: let the loop back off and retry later


def _names_links(session, group_ids: Optional[Iterable[int]] = None) -> list:
    """Active names clans: connected, names_source, ign.write, flag on."""
    from db.models.guildtracker import GuildTrackerLink
    from services.guildtracker_link import SCOPE_NAMES_WRITE, has_scope, link_enabled

    q = session.query(GuildTrackerLink).filter(GuildTrackerLink.connected.is_(True),
                                               GuildTrackerLink.names_source.is_(True))
    if group_ids is not None:
        q = q.filter(GuildTrackerLink.group_id.in_(sorted({int(g) for g in group_ids})))
    return [l for l in q.all() if has_scope(l.scopes, SCOPE_NAMES_WRITE)
            and link_enabled(l.group_id, session=session)]


def _empty_stats() -> dict:
    return {"put": 0, "deleted": 0, "skipped": 0, "unchanged": 0}


def push_users(session, client, user_ids: Iterable[int], stats: Optional[dict] = None) -> dict:
    """The dirty-queue path: recompute these members' mains, then push any
    name that differs from what we last sent, in every names clan they are
    (or were) in. Caller commits."""
    from db.main_accounts import recompute_users

    stats = stats or _empty_stats()
    uids = sorted({int(u) for u in user_ids if u is not None})
    if not uids:
        return stats
    changes = recompute_users(session, uids)
    touched_groups = {g for (_u, g, _o, _n) in changes}
    member_groups = {int(g) for (g,) in _in(
        session, "SELECT DISTINCT uga.group_id FROM user_group_association uga "
                 "JOIN players p ON p.player_id = uga.player_id WHERE p.user_id IN :ids", uids)}
    discord = {int(u): str(d) for u, d in _in(session, "SELECT user_id, discord_id FROM users WHERE user_id IN :ids", uids)
               if d}
    from db.models.guildtracker import GuildTrackerNameState

    sent_groups = {int(g) for (g,) in session.query(GuildTrackerNameState.group_id).filter(
        GuildTrackerNameState.discord_user_id.in_(list(discord.values()))).distinct().all()} if discord else set()
    for link in _names_links(session, member_groups | touched_groups | sent_groups):
        if link.names_off_at is not None:
            continue
        desired = desired_for_group(session, link.group_id, uids)
        sent = sent_state(session, link.group_id)
        try:
            for uid in uids:
                did = discord.get(uid)
                if not did:
                    continue
                want = desired.get(did)
                have = sent.get(did)
                if want is None and have is None:
                    continue
                if want is not None and have is not None and same(want, have["ign"], have["alts"]):
                    stats["unchanged"] += 1
                    continue
                _push_one(session, client, link, did, want, stats)
        except StopLink:
            continue
    return stats


def full_sync(session, client, link, stats: Optional[dict] = None, now: Optional[datetime] = None) -> dict:
    """Compare everything with GuildTracker's list and fix the differences.
    Also refreshes the D5 "not a claimed account" list. Caller commits."""
    from db.main_accounts import recompute_groups
    from services.guildtracker_link import mark_guild_disconnected
    from utils import guildtracker as gt

    stats = stats or _empty_stats()
    now = now or datetime.utcnow()
    gid = int(link.group_id)
    recompute_groups(session, [gid])
    desired = desired_for_group(session, gid)
    try:
        rows = client.igns(link.guild_id)
    except gt.NotConnected:
        mark_guild_disconnected(session, link.guild_id, now)
        return stats
    remote = {str(r.get("user_id")): r for r in rows if r.get("user_id") is not None}

    # D5: members who typed a name that is not one of their claimed accounts.
    from db.models.guildtracker import GuildTrackerNameIssue

    own = {uid: r for uid, r in remote.items() if r.get("source") in ("member", "staff")}
    claimed = claimed_names_by_discord(session, own.keys()) if own else {}
    session.query(GuildTrackerNameIssue).filter(GuildTrackerNameIssue.group_id == gid,
                                                GuildTrackerNameIssue.kind == "unclaimed_name") \
        .delete(synchronize_session=False)
    for uid, r in own.items():
        name = str(r.get("ign") or "")
        if name and name.casefold() not in claimed.get(uid, set()):
            record_issue(session, gid, uid, "unclaimed_name", name)

    # Nicknames Discord refused last time: try again, the server may have
    # fixed the bot's role since.
    failed = {str(d) for (d,) in session.query(GuildTrackerNameIssue.discord_user_id).filter(
        GuildTrackerNameIssue.group_id == gid, GuildTrackerNameIssue.kind == "nickname_failed").all()}
    puts, deletes = diff(desired, remote)
    putting = {uid for uid, _w in puts}
    puts += [(uid, desired[uid]) for uid in sorted(failed) if uid in desired and uid not in putting]
    stats["unchanged"] += len(desired) - len(puts)
    try:
        for uid, want in puts:
            _push_one(session, client, link, uid, want, stats, retry=uid in failed)
        for uid in deletes:
            _push_one(session, client, link, uid, None, stats)
    except StopLink:
        pass
    # Remember exactly what GuildTracker holds from us for members who match.
    pushed = {uid for uid, _w in puts}
    for uid, want in desired.items():
        if uid not in pushed and same(want, (remote.get(uid) or {}).get("ign"), (remote.get(uid) or {}).get("alts")):
            _save_state(session, gid, uid, want)
    link.last_full_sync_at = now
    link.resync_requested_at = None
    return stats


def clear_old_names_clan(session, client, old_group_id: int, new_link) -> dict:
    """After the names clan moves: members only in the old clan get DELETE
    (the new clan's full sync overwrites everyone else). Caller commits."""
    from db.models.guildtracker import GuildTrackerNameState

    stats = _empty_stats()
    new_desired = desired_for_group(session, new_link.group_id)
    rows = session.query(GuildTrackerNameState).filter(GuildTrackerNameState.group_id == int(old_group_id)).all()
    for row in rows:
        if row.discord_user_id not in new_desired:
            try:
                _push_one(session, client, new_link, row.discord_user_id, None, stats)
            except StopLink:
                break
        session.delete(row)
    return stats


def request_resync(session, group_id: int, now: Optional[datetime] = None) -> bool:
    """The settings card's "Re-sync nicknames now". False while cooling down."""
    from services.guildtracker_link import get_link

    link = get_link(session, group_id)
    if link is None or not link.connected:
        return False
    now = now or datetime.utcnow()
    last = link.last_full_sync_at
    pending = link.resync_requested_at
    if pending is not None:
        return True
    if last is not None and (now - last).total_seconds() < RESYNC_COOLDOWN_SECONDS:
        return False
    link.resync_requested_at = now
    return True
