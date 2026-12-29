"""Main account per member, per clan (dev-tracker #47 t504; decisions D1, D2).

A Discord member can have several accounts in one clan. Two things need ONE
of them: the Discord nickname GuildTracker sets (t505) and where voice-time
points land (t507). That one is the member's *main* in that clan:

1. the account they picked (``user_main_choices``), if it is in the clan and
   not hidden;
2. else their non-hidden account in the clan with the most recent in-game
   activity (``player_last_seen``, one indexed row per player; never drops);
3. else their earliest claimed non-hidden account there. There is no claim
   timestamp, so "earliest" is the account DropTracker has known longest
   (``players.date_added``, then lowest id);
4. else none.

**Hidden accounts (D2)** (``/hideme``: ``players.hidden``, or
``users.hidden`` which hides all of them) are never a main, picked or not, and
are never sent anywhere.

The result is stored per (user, clan) in ``user_group_mains`` by
:func:`recompute_users`, called when something that decides it changes (a
pick, a claim or unclaim, hide/unhide, a membership change, plus a periodic
sweep for the clans that use it), so readers only ever call
:func:`main_player_for`.

Membership is read as a set (``user_group_association`` can hold duplicate
rows; see db/point_standings.py). User ids are compared with ``is None``:
user 0 is a real account. Core tables are read with ``text()`` so the unit
suite can run this against SQLite.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Optional, Sequence

from sqlalchemy import bindparam, text

_CHUNK = 500
_FAR_PAST = datetime(1970, 1, 1)


@dataclass(frozen=True)
class Account:
    player_id: int
    hidden: bool
    last_seen: Optional[datetime]
    date_added: Optional[datetime]


# --------------------------------------------------------------------------- #
# Pure
# --------------------------------------------------------------------------- #
def eligible(accounts: Iterable[Account]) -> list:
    """The accounts that may be named anywhere: not hidden."""
    return [a for a in accounts if not a.hidden]


def resolve_main(in_clan: Sequence[Account], chosen_player_id: Optional[int]) -> Optional[int]:
    """The main among a member's accounts in one clan (rules in the module doc)."""
    ok = eligible(in_clan)
    if not ok:
        return None
    if chosen_player_id is not None:
        for a in ok:
            if a.player_id == int(chosen_player_id):
                return a.player_id
    seen = [a for a in ok if a.last_seen is not None]
    if seen:
        return max(seen, key=lambda a: (a.last_seen, -a.player_id)).player_id
    return min(ok, key=lambda a: (a.date_added or _FAR_PAST, a.player_id)).player_id


def alts_for(in_clan: Sequence[Account], main_id: Optional[int]) -> list:
    """The member's other non-hidden accounts in the clan, oldest first."""
    return [a.player_id for a in sorted(eligible(in_clan), key=lambda a: (a.date_added or _FAR_PAST, a.player_id))
            if a.player_id != main_id]


# --------------------------------------------------------------------------- #
# DB reads
# --------------------------------------------------------------------------- #
def _in(session, sql: str, ids: Sequence, params: Optional[dict] = None):
    stmt = text(sql).bindparams(bindparam("ids", expanding=True))
    ids = list(ids)
    for i in range(0, len(ids), _CHUNK):
        yield from session.execute(stmt, {**(params or {}), "ids": ids[i:i + _CHUNK]}).fetchall()


def _parse(v) -> Optional[datetime]:
    if v is None or isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v))
    except ValueError:
        return None


def load_accounts(session, user_ids: Iterable[int]) -> dict:
    """user_id -> {player_id: Account} for the users' non-hardcore accounts."""
    uids = sorted({int(u) for u in user_ids if u is not None})
    out: dict = {u: {} for u in uids}
    if not uids:
        return out
    user_hidden = {int(u): bool(h) for u, h in _in(
        session, "SELECT user_id, hidden FROM users WHERE user_id IN :ids", uids)}
    rows = list(_in(session,
                    "SELECT player_id, user_id, hidden, date_added, world FROM players "
                    "WHERE user_id IN :ids", uids))
    pids = [int(r[0]) for r in rows]
    seen = {int(p): _parse(t) for p, t in _in(
        session, "SELECT player_id, last_seen_at FROM player_last_seen WHERE player_id IN :ids", pids)}
    for pid, uid, hidden, added, world in rows:
        if (world or "main") == "hardcore":
            continue
        uid = int(uid)
        out[uid][int(pid)] = Account(int(pid), bool(hidden) or user_hidden.get(uid, False),
                                     seen.get(int(pid)), _parse(added))
    return out


def memberships(session, player_ids: Iterable[int]) -> dict:
    """player_id -> set of group ids it is a current member of."""
    out: dict = {}
    for pid, gid in _in(session,
                        "SELECT player_id, group_id FROM user_group_association WHERE player_id IN :ids",
                        sorted({int(p) for p in player_ids})):
        out.setdefault(int(pid), set()).add(int(gid))
    return out


def choices(session, user_ids: Iterable[int]) -> dict:
    return {int(u): int(p) for u, p in _in(
        session, "SELECT user_id, player_id FROM user_main_choices WHERE user_id IN :ids",
        sorted({int(u) for u in user_ids}))}


def compute(session, user_ids: Iterable[int], group_ids: Optional[Iterable[int]] = None) -> dict:
    """{(user_id, group_id): (main_player_id, [alt ids], {player_id: Account})}
    for every clan each user has an account in (or only ``group_ids``)."""
    wanted = None if group_ids is None else {int(g) for g in group_ids}
    accounts = load_accounts(session, user_ids)
    member = memberships(session, [p for accs in accounts.values() for p in accs])
    picked = choices(session, accounts.keys())
    out: dict = {}
    for uid, accs in accounts.items():
        by_group: dict = {}
        for pid, acc in accs.items():
            for gid in member.get(pid, ()):
                if wanted is None or gid in wanted:
                    by_group.setdefault(gid, []).append(acc)
        for gid, in_clan in by_group.items():
            main = resolve_main(in_clan, picked.get(uid))
            out[(uid, gid)] = (main, alts_for(in_clan, main), {a.player_id: a for a in in_clan})
    return out


# --------------------------------------------------------------------------- #
# DB writes
# --------------------------------------------------------------------------- #
def recompute_users(session, user_ids: Iterable[int], group_ids: Optional[Iterable[int]] = None,
                    now: Optional[datetime] = None) -> list:
    """Bring ``user_group_mains`` up to date for these users (all their clans,
    or only ``group_ids``). Returns ``[(user_id, group_id, old, new)]`` for
    every row that changed. Caller commits."""
    from db.models.main_account import UserGroupMain

    uids = sorted({int(u) for u in user_ids if u is not None})
    if not uids:
        return []
    now = now or datetime.utcnow()
    wanted = None if group_ids is None else {int(g) for g in group_ids}
    fresh = compute(session, uids, wanted)
    q = session.query(UserGroupMain).filter(UserGroupMain.user_id.in_(uids))
    if wanted is not None:
        q = q.filter(UserGroupMain.group_id.in_(sorted(wanted)))
    stored = {(r.user_id, r.group_id): r for r in q.all()}
    changes = []
    for key, (main, _alts, _accs) in fresh.items():
        row = stored.pop(key, None)
        if main is None:
            if row is not None:
                changes.append((key[0], key[1], row.player_id, None))
                session.delete(row)
            continue
        if row is None:
            session.add(UserGroupMain(user_id=key[0], group_id=key[1], player_id=main, computed_at=now))
            changes.append((key[0], key[1], None, main))
        elif row.player_id != main:
            changes.append((key[0], key[1], row.player_id, main))
            row.player_id = main
            row.computed_at = now
    for (uid, gid), row in stored.items():   # no longer in that clan at all
        changes.append((uid, gid, row.player_id, None))
        session.delete(row)
    session.flush()
    return changes


def recompute_groups(session, group_ids: Iterable[int]) -> list:
    """Every member of these clans (the periodic sweep for linked clans)."""
    gids = sorted({int(g) for g in group_ids})
    if not gids:
        return []
    uids = {int(r[0]) for r in _in(
        session,
        "SELECT DISTINCT p.user_id FROM user_group_association uga "
        "JOIN players p ON p.player_id = uga.player_id "
        "WHERE uga.group_id IN :ids AND p.user_id IS NOT NULL", gids)}
    from db.models.main_account import UserGroupMain

    # Users who had a main here but have no account here any more.
    uids |= {int(u) for (u,) in session.query(UserGroupMain.user_id)
             .filter(UserGroupMain.group_id.in_(gids)).all()}
    return recompute_users(session, uids, gids)


def set_choice(session, user_id: int, player_id: Optional[int]) -> str:
    """Pick (or, with None, clear) the member's main. Only their own,
    non-hidden accounts. Returns "ok" | "not_yours" | "hidden". Recomputes
    their mains; caller commits."""
    from db.models.main_account import UserMainChoice

    if user_id is None:
        raise ValueError("user_id is required")
    row = session.get(UserMainChoice, int(user_id))
    if player_id is None:
        if row is not None:
            session.delete(row)
    else:
        accs = load_accounts(session, [user_id]).get(int(user_id), {})
        acc = accs.get(int(player_id))
        if acc is None:
            return "not_yours"
        if acc.hidden:
            return "hidden"
        if row is None:
            session.add(UserMainChoice(user_id=int(user_id), player_id=int(player_id)))
        else:
            row.player_id = int(player_id)
    session.flush()
    recompute_users(session, [user_id])
    return "ok"


def get_choice(session, user_id: int) -> Optional[int]:
    from db.models.main_account import UserMainChoice

    row = session.get(UserMainChoice, int(user_id))
    return int(row.player_id) if row is not None else None


def main_player_for(session, user_id, group_id) -> Optional[int]:
    """THE reader: the stored main for (user, clan), or None."""
    if user_id is None or group_id is None:
        return None
    from db.models.main_account import UserGroupMain

    row = session.get(UserGroupMain, (int(user_id), int(group_id)))
    return int(row.player_id) if row is not None else None


def user_changed(user_id) -> None:
    """Something that decides a member's main changed (claim, unclaim, hide,
    pick). Queues them for the GuildTracker worker, which recomputes and pushes
    names after a short debounce. Best effort, never raises: the change itself
    has already committed, and the periodic sweep catches anything missed."""
    if user_id is None:
        return
    try:
        from services.guildtracker_names import mark_user_dirty

        mark_user_dirty(int(user_id))
    except Exception:
        pass
    # Clans whose nicknames show main and alts follow too (suggestion #305).
    try:
        from db.models.base import Session
        from services.auto_nickname import request_refresh

        own = Session()
        try:
            request_refresh(own, int(user_id))
        finally:
            own.close()
    except Exception:
        pass
