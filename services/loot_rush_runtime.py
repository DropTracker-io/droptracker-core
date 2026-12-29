"""Loot Rush runtime: an incremental per-drop ledger, change hooks and standings.

How work flows (the cost of every regular step follows NEW or CHANGED drops,
never the size of the event):

* Intake: the event engine's matcher calls :func:`note_drop` for each drop a
  roster player submits. That is one duplicate-safe INSERT of a ledger row
  marked ``dirty``. It takes no lock on the event.
* Change hooks: hiding/unhiding a drop and clan moderation decisions call
  :func:`mark_drops_changed`, which flags that drop's ledger rows dirty again.
* Sweep: the events worker's lifecycle tick calls :func:`tick`. It resolves
  dirty rows once they are ``SETTLE_SECONDS`` old (so the clan's split rows,
  written later in the same drop submission, exist), writes per-player
  credits, applies the per-competitor deltas to the running ``tallies`` and
  republishes standings when they changed.
* Safety nets: every ``SCAN_SECONDS`` a cheap scan picks up split shares a
  roster player took from a looter outside the event, and every
  ``RECONCILE_SECONDS`` (and at the end) a full reconcile compares each
  in-window drop's inputs with the fingerprint stored when it was resolved and
  re-resolves anything a hook missed. Tallies are rebuilt from the ledger then.
* End: :func:`finalize` runs the full reconcile, rebuilds the tallies and
  freezes the standings. Pending drops do not block the end: as with pending
  completions in other event kinds, they simply do not count.

Credit policies:

* ``full_value``: the looter gets the whole stack value.
* ``recorded_shares``: credit exactly as the clan's split-tracked leaderboard
  does (data/submissions/drop.py::_award_split_gp_credits). When the drop has
  ``drop_splits`` rows for the clan, the looter gets one share and each listed
  member gets their share. With no rows the looter keeps the full value. That
  makes the outcome deterministic, so a split can never leave a drop pending.

Locking: only ledger rows (``FOR UPDATE SKIP LOCKED`` on the batch being
resolved) and, for the final few statements of a tick, the Loot Rush settings
row. The ``web_events`` row is never locked here.

Callers own the transaction. All datetimes are naive UTC, like the rest of the
events code.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func, insert, select, update

from db.models import (
    AuditLog,
    Drop,
    DropGroupModeration,
    DropSplit,
    EventLootRush,
    EventTeam,
    EventTeamMember,
    EventWindow,
    ItemList,
    Player,
)
from db.models import EventLootRushCredit as Credit
from db.models import EventLootRushDrop as Decision
from services.loot_rush import Entrant, Rules, public_tracking, source_at
from services.event_lightning import load_snapshots, loot_multiplier
from services.split_credits import group_has_split_tracking
from utils.event_window import effective_window_start

SETTLE_SECONDS = 120
SCAN_SECONDS = 600
RECONCILE_SECONDS = 6 * 3600
# Most ledger rows one tick resolves for one event. Normal intake is far
# below this (a 500-player event sees ~70 drops a minute).
TICK_BUDGET = 5000
BATCH = 500
# A noted drop not yet visible (its submission still committing) is retried
# this long before it is treated as removed.
MISSING_GRACE = timedelta(hours=1)
# Per-drop ledger rows are deleted this long after the event is finalized.
# The frozen final standings are kept.
RETENTION_DAYS = 30
MAX_GP = 2**63 - 1
REVIEW_DECISIONS = ("approve", "exclude", "reset")


def _batches(values, size=BATCH):
    values = list(values)
    for i in range(0, len(values), size):
        yield values[i : i + size]


def _insert_ignore(s, rows):
    if not rows:
        return
    stmt = (
        insert(Decision.__table__)
        .prefix_with("IGNORE", dialect="mysql")
        .prefix_with("IGNORE", dialect="mariadb")
        .prefix_with("OR IGNORE", dialect="sqlite")
    )
    for chunk in _batches(rows):
        s.execute(stmt, chunk)


# --------------------------------------------------------------------------- #
# Intake and change hooks (hot paths: one statement each, no event lock)
# --------------------------------------------------------------------------- #
def note_drop(s, event_id, drop_id, received_at=None):
    """Record that a roster player's drop may count for ``event_id``.

    Called by the event engine for every roster drop of an event with saved
    rules (the matcher skips any without). A duplicate (a replayed envelope)
    is ignored."""
    if type(drop_id) is not int or drop_id <= 0:
        return
    _insert_ignore(
        s,
        [
            {
                "event_id": event_id,
                "drop_id": drop_id,
                "received_at": received_at or datetime.now(),
                "outcome": "new",
                "dirty": True,
                "revision": 0,
            }
        ],
    )


def mark_drops_changed(s, drop_ids):
    """Re-resolve these drops in every Loot Rush ledger that holds them.

    For hide/unhide and moderation changes. Uses the (drop_id, event_id)
    index, so it is a no-op lookup for the vast majority of drops. Never
    raises: a ledger refresh must not break the caller's own change."""
    ids = sorted({int(d) for d in drop_ids or () if isinstance(d, int) and d > 0})
    if not ids:
        return
    try:
        s.execute(
            update(Decision)
            .where(Decision.drop_id.in_(ids), Decision.dirty == False)
            .values(dirty=True, updated_at=func.now())
            .execution_options(synchronize_session=False)
        )
    except Exception:
        import logging

        logging.getLogger(__name__).warning("Loot Rush change hook failed", exc_info=True)


# --------------------------------------------------------------------------- #
# Rules and per-event context
# --------------------------------------------------------------------------- #
def _rules(event, row):
    if not row or not isinstance(row.config, dict) or row.config.get("version") != 1:
        raise ValueError("Configure the Loot Rush rules first.")
    if event.mode != "standard":
        raise ValueError("Loot Rush runs inside one clan.")
    start = effective_window_start(event.starts_at, event.activated_at)
    if not start or not event.ends_at:
        raise ValueError("Set both event dates.")
    cfg = row.config
    sources = cfg["sources"]
    return Rules(
        event.group_id,
        int(start.timestamp()),
        int(event.ends_at.timestamp()),
        cfg["ranking"],
        cfg["credit"],
        cfg.get("competitors", "individual"),
        None if sources == {"mode": "all"} else frozenset(sources.get("npc_ids", [])),
    )


def validate_activation(s, event):
    row = s.get(EventLootRush, event.id)
    rules = _rules(event, row)
    slots = row.config.get("_tracking", {}).get("slots", [])
    if slots and (not event.starts_at or slots[0]["start"] < int(event.starts_at.timestamp())
                  or slots[-1]["end"] > rules.end):
        raise ValueError("Update the boss rotation to fit the event dates.")
    if rules.credit == "recorded_shares" and not group_has_split_tracking(s, event.group_id):
        raise ValueError("Turn on clan split tracking before starting.")


@dataclass
class _Ctx:
    event: object
    row: EventLootRush
    rules: Rules
    start: datetime
    end: datetime
    windows: list | None
    settings: str
    roster_json: dict
    roster_changed: bool
    added: set
    collection_keys: set = field(default_factory=set)
    entrants: dict = field(default_factory=dict)
    # Lightning rounds (suggestion #306): each multiplies the value of the
    # drops that fall in it.
    lightning: list = field(default_factory=list)
    # Set when any ledger row's outcome or credits changed (pending counts
    # move even when no GP does).
    touched: bool = False

    @property
    def team(self):
        return self.rules.competitors == "team"

    def key(self, player_id):
        return self.entrants[player_id].team_id if self.team else player_id


def _roster(s, event_id, saved, now):
    """Merge the live roster into the saved snapshot.

    A competitor's first observed team is kept, so a later team edit never
    moves historical GP. EventTeamMember stores no departure time, so the
    first sweep that sees a player gone stamps one. Names follow renames.
    Returns (roster, changed, newly_added_player_ids)."""
    saved = {k: list(v) for k, v in (saved or {}).items()}
    before = json.dumps(saved, sort_keys=True)
    rows = s.execute(
        select(
            EventTeamMember.player_id,
            EventTeamMember.joined_at,
            EventTeam.id,
            EventTeam.name,
            Player.player_name,
        )
        .select_from(EventTeamMember)
        .join(EventTeam, EventTeamMember.team_id == EventTeam.id)
        .join(Player, Player.player_id == EventTeamMember.player_id)
        .where(EventTeam.event_id == event_id, EventTeamMember.event_id == event_id)
    ).all()
    present, added = set(), set()
    for pid, joined, tid, team, name in rows:
        key = str(pid)
        present.add(key)
        if key not in saved:
            saved[key] = [int(joined.timestamp()), tid, team, name, None]
            added.add(pid)
            continue
        entry = saved[key]
        if entry[1] == tid:
            entry[2] = team
        entry[3] = name
        if entry[4] is not None:
            # Rejoined after leaving: counts again from now on, same team.
            entry[0], entry[4] = int(now.timestamp()), None
            added.add(pid)
    for key in saved.keys() - present:
        if saved[key][4] is None:
            saved[key][4] = int(now.timestamp())
    return saved, json.dumps(saved, sort_keys=True) != before, added


def _context(s, event, now, row=None):
    row = row or s.get(EventLootRush, event.id)
    rules = _rules(event, row)
    start = effective_window_start(event.starts_at, event.activated_at)
    windows = None
    if getattr(event, "schedule_config", None):
        windows = [
            (a, b)
            for a, b in s.execute(
                select(EventWindow.starts_at, EventWindow.ends_at)
                .where(EventWindow.event_id == event.id)
                .order_by(EventWindow.starts_at)
            )
        ]
    roster, changed, added = _roster(s, event.id, row.roster, now)
    # Everything outside the drop itself that decides its outcome. Part of
    # each drop's fingerprint, so a settings change re-resolves on reconcile.
    # Keep existing reviews for unchanged evidence. Source eligibility is
    # independently checked on every resolution, including staff approvals.
    evidence = dict(row.config)
    tracking = evidence.pop("_tracking", None)
    if tracking:
        evidence["sources"] = tracking["original"]
    settings = json.dumps(
        [
            evidence,
            getattr(event, "submission_policy", None) or "all",
            bool(getattr(event, "requires_confirmation", False)),
            [[str(a), str(b)] for a, b in windows or []],
        ],
        sort_keys=True,
        default=str,
    )
    ctx = _Ctx(
        event,
        row,
        rules,
        start,
        event.ends_at,
        windows,
        settings,
        roster,
        changed,
        added,
    )
    ctx.lightning = load_snapshots(s, [event.id]).get(event.id, [])
    ctx.entrants = {int(pid): Entrant(v[0], v[1], v[4]) for pid, v in roster.items()}
    return ctx


# --------------------------------------------------------------------------- #
# Resolution
# --------------------------------------------------------------------------- #
_DROP_COLUMNS = (
    Drop.drop_id,
    Drop.player_id,
    Drop.npc_id,
    Drop.item_id,
    Drop.value,
    Drop.quantity,
    Drop.hidden,
    Drop.source,
    Drop.date_added,
)


def _multiplier(ctx, d):
    if not ctx.lightning:
        return 1
    return loot_multiplier(ctx.lightning, d.date_added, d.npc_id, d.item_id)


def _fingerprint(ctx, d, shares, mod):
    parts = [
        d.player_id,
        d.npc_id,
        d.value,
        d.quantity,
        bool(d.hidden),
        d.source,
        str(d.date_added),
        mod,
        shares if ctx.rules.credit == "recorded_shares" else [],
        ctx.settings,
    ]
    multiplier = _multiplier(ctx, d)
    if multiplier != 1:
        # Only then, so adding a round never re-opens drops it doesn't touch.
        parts.append(multiplier)
    payload = json.dumps(parts, default=str)
    return hashlib.blake2b(payload.encode(), digest_size=16).hexdigest()


def _inputs(s, ctx, drop_ids):
    """Drops, the clan's split rows and moderation rows for these IDs."""
    drops = {}
    for ids in _batches(drop_ids):
        for d in s.execute(select(*_DROP_COLUMNS).where(Drop.drop_id.in_(ids))):
            drops[d.drop_id] = d
    return (drops, *_shares_mods(s, ctx, drop_ids))


def _in_scope(ctx, d):
    if not ctx.start <= d.date_added < ctx.end:
        return False
    if ctx.windows is not None and not any(a <= d.date_added < b for a, b in ctx.windows):
        return False
    source = source_at(ctx.row.config, int(d.date_added.timestamp()))
    return source is not None and (source["mode"] == "all" or d.npc_id in source["npc_ids"])


def _resolve(ctx, d, shares, mod, review):
    """(outcome, reason, {player_id: (team_id, gp)}) for one drop."""
    if d is None:
        return "excluded", "removed", {}
    if not _in_scope(ctx, d):
        return "excluded", "outside the event's window or sources", {}
    policy = getattr(ctx.event, "submission_policy", None) or "all"
    if d.hidden:
        return "excluded", "hidden", {}
    if mod in ("excluded", "rejected"):
        return "excluded", "clan moderation", {}
    if d.source and policy == "api_only":
        return "excluded", "submission policy", {}
    if review == "exclude":
        return "excluded", "staff", {}

    value, quantity = int(d.value or 0), int(d.quantity or 0)
    total = max(value, 0) * max(quantity, 0)
    if total > MAX_GP:
        return "excluded", "invalid value", {}
    raw = {d.player_id: total}
    if ctx.rules.credit == "recorded_shares" and shares:
        # The clan board's rule: the looter keeps one share, each member
        # listed in drop_splits gets theirs.
        raw = {d.player_id: min(gp for _, gp in shares)}
        for pid, gp in shares:
            if pid != d.player_id:
                raw[pid] = max(int(gp), 0)

    multiplier = _multiplier(ctx, d)
    if multiplier != 1:
        raw = {pid: min(gp * multiplier, MAX_GP) for pid, gp in raw.items()}
    ts = int(d.date_added.timestamp())
    credits = {
        pid: (ctx.key(pid) if ctx.team else None, gp)
        for pid, gp in raw.items()
        if pid in ctx.entrants and ctx.entrants[pid].eligible(ts)
    }
    if not credits:
        return "excluded", "no entrant eligible", {}
    if mod not in (None, "approved"):
        return "pending", "clan moderation", {}
    needs_confirmation = bool(getattr(ctx.event, "requires_confirmation", False)) or (
        d.source and policy != "all"
    )
    if needs_confirmation and review != "approve":
        return "pending", "confirmation", {}
    return "credited", None, credits


def _process(s, ctx, items, inputs=None, *, now=None):
    """Resolve locked ledger rows. Returns [(competitor, old_gp, new_gp)],
    one entry per competitor whose GP for a drop changed.

    With ``now``, a freshly noted drop that is not visible yet stays dirty
    (its submission may still be committing) for up to MISSING_GRACE."""
    if not items:
        return []
    ids = [i.drop_id for i in items]
    drops, shares, mods = inputs or _inputs(s, ctx, ids)
    old = {}
    for ids_chunk in _batches(ids):
        for c in s.scalars(
            select(Credit).where(Credit.event_id == ctx.event.id, Credit.drop_id.in_(ids_chunk))
        ):
            old.setdefault(c.drop_id, {})[c.player_id] = c
    changes = []
    for item in items:
        d = drops.get(item.drop_id)
        if (
            d is None
            and now is not None
            and item.outcome == "new"
            and item.received_at is not None
            and item.received_at > now - MISSING_GRACE
        ):
            continue
        split = shares.get(item.drop_id, [])
        mod = mods.get(item.drop_id)
        fingerprint = _fingerprint(ctx, d, split, mod) if d is not None else None
        if item.fingerprint is not None and item.fingerprint != fingerprint:
            # A staff decision covered the drop as it was, not as it is now.
            item.review = None
        outcome, reason, desired = _resolve(ctx, d, split, mod, item.review)

        current = old.get(item.drop_id, {})
        before, after = {}, {}
        for c in current.values():
            k = c.team_id if ctx.team else c.player_id
            before[k] = before.get(k, 0) + int(c.gp)
        for pid, (team, gp) in desired.items():
            k = team if ctx.team else pid
            after[k] = after.get(k, 0) + gp
        prior = {pid: (c.team_id, int(c.gp)) for pid, c in current.items()}
        if prior != desired:
            for pid, c in current.items():
                if pid not in desired:
                    s.delete(c)
            for pid, (team, gp) in desired.items():
                c = current.get(pid)
                if c is None:
                    s.add(
                        Credit(
                            event_id=ctx.event.id,
                            drop_id=item.drop_id,
                            player_id=pid,
                            team_id=team,
                            gp=gp,
                        )
                    )
                else:
                    c.team_id, c.gp = team, gp
        if (item.outcome, item.reason) != (outcome, reason) or prior != desired:
            item.revision = (item.revision or 0) + 1
            ctx.touched = True
        item.outcome, item.reason, item.fingerprint = outcome, reason, fingerprint
        ctx.collection_keys.update(before.keys() | after.keys())
        item.dirty = False
        if d is not None:
            item.received_at = d.date_added
        for k in before.keys() | after.keys():
            if before.get(k, 0) != after.get(k, 0):
                changes.append((k, before.get(k, 0), after.get(k, 0)))
    s.flush()
    return changes


def _drain(s, ctx, now, *, settle=True, budget=TICK_BUDGET):
    """Resolve the event's dirty ledger rows, oldest first."""
    changes, done = [], 0
    cutoff = now - timedelta(seconds=SETTLE_SECONDS) if settle else None
    skip = set()
    while budget is None or done < budget:
        size = BATCH if budget is None else min(BATCH, budget - done)
        query = select(Decision).where(Decision.event_id == ctx.event.id, Decision.dirty == True)
        if cutoff is not None:
            query = query.where(Decision.updated_at <= cutoff)
        if skip:
            query = query.where(Decision.drop_id.not_in(skip))
        items = s.scalars(
            query.order_by(Decision.updated_at, Decision.drop_id)
            .limit(size)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        ).all()
        if not items:
            break
        changes.extend(_process(s, ctx, items, now=now if settle else None))
        done += len(items)
        # Rows a hook re-dirtied mid-batch stay dirty for the next tick.
        skip.update(i.drop_id for i in items)
        if len(items) < size:
            break
    return changes


# --------------------------------------------------------------------------- #
# Discovery and reconcile (safety nets)
# --------------------------------------------------------------------------- #
def _window_filter(ctx, until):
    conds = [Drop.date_added >= ctx.start, Drop.date_added < until]
    if ctx.rules.npc_ids is not None:
        conds.append(Drop.npc_id.in_(sorted(ctx.rules.npc_ids)))
    return conds


def _discover_players(s, ctx, players, until):
    """Ledger rows for every in-window drop of these players."""
    rows = []
    for ids in _batches(sorted(players)):
        for did, when in s.execute(
            select(Drop.drop_id, Drop.date_added).where(
                Drop.player_id.in_(ids), *_window_filter(ctx, until)
            )
        ):
            rows.append({"event_id": ctx.event.id, "drop_id": did, "received_at": when})
    _insert_ignore(s, rows)


def _discover_splits(s, ctx, until, since):
    """Shares roster players took from a looter outside the event."""
    if ctx.rules.credit != "recorded_shares" or not ctx.entrants:
        return
    rows = []
    for ids in _batches(sorted(ctx.entrants)):
        query = (
            select(Drop.drop_id, Drop.date_added)
            .join(DropSplit, DropSplit.drop_id == Drop.drop_id)
            .where(
                DropSplit.group_id == ctx.rules.group_id,
                DropSplit.player_id.in_(ids),
                *_window_filter(ctx, until),
            )
        )
        if since is not None:
            query = query.where(DropSplit.date_added >= since)
        for did, when in s.execute(query):
            rows.append({"event_id": ctx.event.id, "drop_id": did, "received_at": when})
    _insert_ignore(s, rows)


def _reconcile(s, ctx, until):
    """Full safety net: every in-window drop of every entrant, plus split
    shares, compared with the stored fingerprint. Anything new or changed is
    marked dirty for :func:`_drain`. Reads, and writes only the differences."""
    if "_tracking" in ctx.row.config:
        # A removed boss is invisible to the new discovery query. Recheck
        # membership independently of evidence, including outside split drops.
        changed = []
        for d in s.execute(
            select(Drop.drop_id, Drop.date_added, Drop.npc_id, Decision.outcome, Decision.reason)
            .join(Decision, Decision.drop_id == Drop.drop_id)
            .where(Decision.event_id == ctx.event.id, Decision.dirty == False)
        ):
            if _in_scope(ctx, d):
                if d.reason == "outside the event's window or sources":
                    changed.append(d.drop_id)
            elif d.outcome != "excluded":
                changed.append(d.drop_id)
        _mark_dirty(s, ctx.event.id, changed)
    _discover_splits(s, ctx, until, None)
    for players in _batches(sorted(ctx.entrants), 25):
        found = {
            d.drop_id: d
            for d in s.execute(
                select(*_DROP_COLUMNS).where(Drop.player_id.in_(players), *_window_filter(ctx, until))
            )
        }
        _compare(s, ctx, found)
    # Ledger rows whose drop was deleted, or that the scans above no longer
    # reach (split rows removed): re-resolve them.
    stale = s.scalars(
        select(Decision.drop_id)
        .outerjoin(Drop, Drop.drop_id == Decision.drop_id)
        .where(
            Decision.event_id == ctx.event.id,
            Decision.outcome != "excluded",
            Decision.dirty == False,
            Drop.drop_id.is_(None),
        )
    ).all()
    _mark_dirty(s, ctx.event.id, stale)
    if ctx.rules.credit == "recorded_shares":
        # Credited ledger rows from outside looters: re-check their shares.
        outside = s.execute(
            select(Decision.drop_id)
            .join(Drop, Drop.drop_id == Decision.drop_id)
            .where(
                Decision.event_id == ctx.event.id,
                Decision.dirty == False,
                Drop.player_id.not_in(sorted(ctx.entrants) or [0]),
            )
        ).scalars().all()
        for ids in _batches(outside):
            found = {d.drop_id: d for d in s.execute(select(*_DROP_COLUMNS).where(Drop.drop_id.in_(ids)))}
            _compare(s, ctx, found)


def _compare(s, ctx, found):
    if not found:
        return
    ids = sorted(found)
    shares, mods = _shares_mods(s, ctx, ids)
    stored = {}
    for chunk in _batches(ids):
        for did, fingerprint, dirty in s.execute(
            select(Decision.drop_id, Decision.fingerprint, Decision.dirty).where(
                Decision.event_id == ctx.event.id, Decision.drop_id.in_(chunk)
            )
        ):
            stored[did] = (fingerprint, dirty)
    missing, changed = [], []
    for did, d in found.items():
        if did not in stored:
            missing.append({"event_id": ctx.event.id, "drop_id": did, "received_at": d.date_added})
            continue
        fingerprint, dirty = stored[did]
        if not dirty and fingerprint != _fingerprint(ctx, d, shares.get(did, []), mods.get(did)):
            changed.append(did)
    _insert_ignore(s, missing)
    _mark_dirty(s, ctx.event.id, changed)


def _shares_mods(s, ctx, ids):
    shares, mods = {}, {}
    for chunk in _batches(ids):
        if ctx.rules.credit == "recorded_shares":
            for did, pid, gp in s.execute(
                select(DropSplit.drop_id, DropSplit.player_id, DropSplit.split_value).where(
                    DropSplit.group_id == ctx.rules.group_id, DropSplit.drop_id.in_(chunk)
                )
            ):
                shares.setdefault(did, []).append([int(pid), int(gp)])
        for did, status in s.execute(
            select(DropGroupModeration.drop_id, DropGroupModeration.status).where(
                DropGroupModeration.group_id == ctx.rules.group_id,
                DropGroupModeration.drop_id.in_(chunk),
            )
        ):
            mods[did] = status
    for rows in shares.values():
        rows.sort()
    return shares, mods


def _mark_dirty(s, event_id, drop_ids):
    for chunk in _batches(sorted(set(drop_ids))):
        s.execute(
            update(Decision)
            .where(Decision.event_id == event_id, Decision.drop_id.in_(chunk))
            .values(dirty=True, updated_at=func.now())
            .execution_options(synchronize_session=False)
        )


# --------------------------------------------------------------------------- #
# Tallies and standings
# --------------------------------------------------------------------------- #
def _sql_tallies(s, ctx, keys=None):
    """Per-competitor GP rebuilt from the ledger (all, or only ``keys``)."""
    key = Credit.team_id if ctx.team else Credit.player_id
    where = [Credit.event_id == ctx.event.id]
    result = {}
    chunks = [None] if keys is None else list(_batches(sorted(keys)))
    for chunk in chunks:
        cond = where + ([key.in_(chunk)] if chunk is not None else [])
        if ctx.rules.ranking == "total_gp":
            query = select(key, func.sum(Credit.gp)).where(*cond).group_by(key)
        else:
            per_drop = (
                select(key.label("k"), func.sum(Credit.gp).label("gp"))
                .where(*cond)
                .group_by(key, Credit.drop_id)
                .subquery()
            )
            query = select(per_drop.c.k, func.max(per_drop.c.gp)).group_by(per_drop.c.k)
        for k, gp in s.execute(query):
            if k is not None:
                result[int(k)] = int(gp or 0)
        for k in chunk or ():
            result.setdefault(int(k), 0)
    return result


def _apply(tallies, ranking, changes):
    """Fold per-drop GP changes into the running tallies. Returns the
    competitors whose largest drop shrank and must be recomputed."""
    recompute = set()
    for k, old, new in changes:
        current = tallies.get(k, 0)
        if ranking == "total_gp":
            tallies[k] = current + new - old
        elif new > current:
            tallies[k] = new
        elif old >= current and new < old:
            recompute.add(k)
    return recompute


def _pending_count(s, event_id):
    return int(
        s.scalar(
            select(func.count())
            .select_from(Decision)
            .where(Decision.event_id == event_id, Decision.outcome == "pending")
        )
        or 0
    )


PREVIEW_ITEMS = 3


def _collections(s, event_id, team, keys):
    """One item stack per entrant. Sum split GP before joining the physical
    drop so two teammates sharing a drop never double its quantity."""
    key = Credit.team_id if team else Credit.player_id
    result = {}
    for chunk in _batches(sorted(keys)):
        per_drop = (
            select(key.label("entrant"), Credit.drop_id, func.sum(Credit.gp).label("gp"))
            .where(Credit.event_id == event_id, key.in_(chunk))
            .group_by(key, Credit.drop_id)
            .subquery()
        )
        value = func.sum(per_drop.c.gp)
        query = (
            select(per_drop.c.entrant, Drop.item_id, ItemList.item_name,
                   func.sum(Drop.quantity), value, func.max(per_drop.c.gp))
            .join_from(per_drop, Drop, Drop.drop_id == per_drop.c.drop_id)
            .outerjoin(ItemList, ItemList.item_id == Drop.item_id)
            .where(Drop.hidden.is_not(True), Drop.quantity > 0, Drop.item_id > 0)
            .group_by(per_drop.c.entrant, Drop.item_id, ItemList.item_name)
            .order_by(per_drop.c.entrant, value.desc(), Drop.item_id)
        )
        for entrant, item, name, quantity, gp, best in s.execute(query):
            result.setdefault(entrant, []).append({
                "item_id": item, "name": name or f"Item #{item}",
                "quantity": str(int(quantity)), "gp": str(int(gp)), "best_gp": str(int(best)),
            })
    return result


def _attach_collections(s, ctx, payload, rebuild, final):
    # Reuse unchanged previews. Keep full stacks only in the frozen result,
    # since the individual credits expire after the retention period.
    previous = {r["competitor_id"]: r for r in (ctx.row.live_standings or {}).get("standings", [])}
    rows = payload["standings"]
    keys = set(ctx.collection_keys)
    keys.update(r["competitor_id"] for r in rows
                if rebuild or final or "items" not in previous.get(r["competitor_id"], {}))
    stacks = _collections(s, ctx.event.id, ctx.team, keys)
    for entry in rows:
        k = entry["competitor_id"]
        if k in keys:
            items = stacks.get(k, [])
            entry["items"] = items if final else items[:PREVIEW_ITEMS]
            entry["item_count"] = len(items)
        else:
            entry["items"] = previous[k]["items"]
            entry["item_count"] = previous[k]["item_count"]


def collection_view(s, event, competitor_id=None):
    """The event route checks the same access rules for previews and details."""
    board = standings(s, event)
    if not board:
        return None
    rows = board["standings"]
    if competitor_id is None:
        if board["status"] != "final":
            return board
        return {**board, "standings": [
            {**r, "items": r["items"][:PREVIEW_ITEMS]} if "items" in r else r for r in rows
        ]}
    entry = next((r for r in rows if r["competitor_id"] == competitor_id), None)
    if not entry or "items" not in entry:
        return None
    items = entry["items"]
    if board["status"] != "final":
        team = board["rules"]["competitors"] == "team"
        items = _collections(s, event.id, team, {competitor_id}).get(competitor_id, [])
    return {"event_id": event.id, "competitor_id": competitor_id,
            "revision": board["revision"], "items": items}


def _payload(ctx, tallies, pending, status, ends_at, as_of):
    names = {}
    for pid, v in ctx.roster_json.items():
        if ctx.team:
            if v[1] is not None:
                names.setdefault(int(v[1]), v[2])
        else:
            names[int(pid)] = v[3]
    competitors = set(names) | {k for k, gp in tallies.items() if gp}
    order = sorted(competitors, key=lambda k: (-tallies.get(k, 0), k))
    rows = []
    for index, k in enumerate(order, 1):
        gp = tallies.get(k, 0)
        rank = rows[-1]["rank"] if rows and int(rows[-1]["gp"]) == gp else index
        rows.append(
            {
                "competitor_id": k,
                "gp": str(gp),
                "rank": rank if gp else None,
                "name": names.get(k) or ("Team" if ctx.team else "Player"),
            }
        )
    return {
        "event_id": ctx.event.id,
        **public_tracking(ctx.row.config, as_of, ctx.rules.start),
        "starts_at": int(ctx.start.timestamp()),
        "ends_at": ends_at,
        "status": status,
        "pending_count": pending,
        "standings": rows,
    }


def _publish(s, ctx, changes, now, *, rebuild=False, final=False, until=None, stamps=None):
    """Apply deltas to the tallies and republish standings, under a short lock
    on the settings row (the last writes of the transaction)."""
    expected = ctx.row.config
    row = s.get(EventLootRush, ctx.event.id, with_for_update=True, populate_existing=True)
    if row is None or row.finalized_at is not None:
        return None
    if row.config != expected:
        raise ValueError("Tracking changed during scoring. Retry with the new rules.")
    ctx.row = row
    # Another writer may have merged roster changes since we read it.
    if ctx.roster_changed:
        merged = dict(row.roster or {})
        merged.update(ctx.roster_json)
        row.roster = merged
        ctx.roster_json = merged
    tallies = None if rebuild else row.tallies
    if tallies is None:
        tallies = _sql_tallies(s, ctx)
    else:
        tallies = {int(k): int(v) for k, v in tallies.items()}
        recompute = _apply(tallies, ctx.rules.ranking, changes)
        if recompute:
            tallies.update(_sql_tallies(s, ctx, recompute))
    serial = {str(k): str(v) for k, v in sorted(tallies.items()) if v}
    if row.tallies != serial:
        row.tallies = serial
    for attr, value in (stamps or {}).items():
        setattr(row, attr, value)
    payload = _payload(
        ctx,
        tallies,
        _pending_count(s, ctx.event.id),
        "final" if final else "provisional",
        int((until or ctx.end).timestamp()) if final else int(ctx.end.timestamp()),
        int((until or now).timestamp()) - int(final),
    )
    _attach_collections(s, ctx, payload, rebuild, final)
    previous = dict(row.live_standings or {})
    revision = previous.pop("revision", 0)
    if payload != previous:
        revision += 1
        if not final:
            row.live_standings = {**payload, "revision": revision}
    payload["revision"] = revision
    if final:
        row.final_standings = payload
        row.finalized_at = now
    s.flush()
    return payload


def _due(stamp, now, seconds):
    return stamp is None or stamp <= now - timedelta(seconds=seconds)


def tick(s, event, now):
    """One sweep step for an active event. Returns the standings payload, or
    None when there is nothing to do. The caller commits."""
    if getattr(event, "kind", None) != "loot_rush" or event.status != "active":
        return None
    row = s.get(EventLootRush, event.id)
    if row is None or row.finalized_at is not None:
        return None
    ctx = _context(s, event, now, row)
    until = min(ctx.end, now)
    stamps = {}
    if ctx.added:
        _discover_players(s, ctx, ctx.added, until)
    rebuild = _due(row.reconciled_at, now, RECONCILE_SECONDS)
    if rebuild:
        _reconcile(s, ctx, until)
        stamps["reconciled_at"] = stamps["scanned_at"] = now
    elif _due(row.scanned_at, now, SCAN_SECONDS):
        since = row.scanned_at - timedelta(hours=1) if row.scanned_at else None
        _discover_splits(s, ctx, until, since)
        stamps["scanned_at"] = now
    changes = _drain(s, ctx, now)
    # Slot transitions must publish even if nobody has had a drop.
    display = public_tracking(row.config, int(now.timestamp()), ctx.rules.start)
    transition = any((row.live_standings or {}).get(k) != v for k, v in display.items())
    if not (ctx.collection_keys or ctx.touched or rebuild or ctx.roster_changed or transition):
        if stamps:
            ctx_config = row.config
            locked = s.get(EventLootRush, event.id, with_for_update=True, populate_existing=True)
            if locked.config != ctx_config:
                raise ValueError("Tracking changed during scoring.")
            for attr, value in stamps.items():
                setattr(locked, attr, value)
            s.flush()
        return row.live_standings
    return _publish(s, ctx, changes, now, rebuild=rebuild, stamps=stamps)


def finalize(s, event, now):
    """Freeze final standings. Runs the full reconcile and resolves every
    dirty row immediately. Pending drops are reported, not counted, and never
    block the end. Returns the final payload (None without settings)."""
    if getattr(event, "kind", None) != "loot_rush":
        return None
    row = s.get(EventLootRush, event.id)
    if row is None:
        return None
    if row.finalized_at is not None:
        return row.final_standings
    ctx = _context(s, event, now, row)
    until = min(ctx.end, now)
    if ctx.added:
        _discover_players(s, ctx, ctx.added, until)
    _reconcile(s, ctx, until)
    _drain(s, ctx, now, settle=False, budget=None)
    return _publish(
        s,
        ctx,
        [],
        now,
        rebuild=True,
        final=True,
        until=until,
        stamps={"reconciled_at": now, "scanned_at": now},
    )


def prune(s, now, limit=5000):
    """Delete per-drop ledger rows of events finalized more than
    RETENTION_DAYS ago, a bounded batch per call. Final standings stay."""
    cutoff = now - timedelta(days=RETENTION_DAYS)
    for (event_id,) in s.execute(
        select(EventLootRush.event_id)
        .where(EventLootRush.finalized_at <= cutoff, EventLootRush.pruned_at.is_(None))
        .limit(5)
    ).all():
        ids = s.scalars(
            select(Decision.drop_id).where(Decision.event_id == event_id).limit(limit)
        ).all()
        if ids:
            for chunk in _batches(ids):
                s.execute(
                    Credit.__table__.delete().where(
                        Credit.event_id == event_id, Credit.drop_id.in_(chunk)
                    )
                )
                s.execute(
                    Decision.__table__.delete().where(
                        Decision.event_id == event_id, Decision.drop_id.in_(chunk)
                    )
                )
            return
        s.execute(
            update(EventLootRush)
            .where(EventLootRush.event_id == event_id)
            .values(pruned_at=now)
            .execution_options(synchronize_session=False)
        )


# --------------------------------------------------------------------------- #
# Reads and staff review
# --------------------------------------------------------------------------- #
def standings(s, event):
    if event.kind != "loot_rush" or event.status not in ("active", "past"):
        return None
    row = s.get(EventLootRush, event.id)
    if row:
        return row.final_standings if event.status == "past" else row.live_standings


def placements(s, event, limit):
    data = standings(s, event)
    if not data:
        return []
    team = data["rules"].get("competitors") == "team"
    return [
        {
            "team_id": r["competitor_id"] if team else None,
            "name": r["name"],
            "rank": r["rank"],
            "score": int(r["gp"]),
            "score_text": f"{int(r['gp']):,} GP",
        }
        for r in data["standings"]
        if r["rank"]
    ][:limit]


def review_queue(s, event, limit=100):
    """Pending drops, with enough detail to judge them. Event admins only
    (the route checks)."""
    if event.kind != "loot_rush" or event.status != "active":
        raise ValueError("Loot Rush is not active.")
    rows = s.execute(
        select(
            Decision.drop_id,
            Decision.revision,
            Decision.reason,
            Drop.player_id,
            Drop.npc_id,
            Drop.value,
            Drop.quantity,
            Drop.date_added,
            Player.player_name,
        )
        .outerjoin(Drop, Drop.drop_id == Decision.drop_id)
        .outerjoin(Player, Player.player_id == Drop.player_id)
        .where(Decision.event_id == event.id, Decision.outcome == "pending")
        .order_by(Decision.drop_id)
        .limit(limit)
    ).all()
    return [
        {
            "drop_id": r.drop_id,
            "revision": r.revision,
            "reason": r.reason or "",
            "player_name": r.player_name,
            "npc_id": r.npc_id,
            "gp": str(max(int(r.value or 0), 0) * max(int(r.quantity or 0), 0)),
            "received_at": int(r.date_added.timestamp()) if r.date_added else None,
        }
        for r in rows
    ]


def review(s, event, actor, body, now):
    """Approve, exclude or reset one pending drop. Authorization is the
    caller's. Re-resolves only that drop."""
    if (
        not isinstance(body, dict)
        or set(body) != {"drop_id", "revision", "decision"}
        or any(type(body[k]) is not int for k in ("drop_id", "revision"))
        or body["decision"] not in REVIEW_DECISIONS
    ):
        raise ValueError("Expected drop_id, revision and decision.")
    if event.kind != "loot_rush" or event.status != "active":
        raise ValueError("Loot Rush is not active.")
    row = s.get(EventLootRush, event.id)
    if row is None or row.finalized_at is not None:
        raise ValueError("Loot Rush is not active.")
    item = s.get(
        Decision, (event.id, body["drop_id"]), with_for_update=True, populate_existing=True
    )
    if not item or item.revision != body["revision"] or item.outcome == "new":
        raise ValueError("Drop unavailable or changed. Reload before reviewing.")
    ctx = _context(s, event, now, row)
    before = item.review
    item.review = None if body["decision"] == "reset" else body["decision"]
    changes = _process(s, ctx, [item])
    item.revision += 1
    s.add(
        AuditLog(
            actor_user_id=actor,
            group_id=event.group_id,
            event_id=event.id,
            action="loot_rush.review",
            target=f"drop.{item.drop_id}",
            before=json.dumps({"review": before, "revision": body["revision"]}),
            after=json.dumps(body),
        )
    )
    s.flush()
    return _publish(s, ctx, changes, now)
