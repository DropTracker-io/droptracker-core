"""The GuildTracker link loop (dev-tracker #47), run inside
``droptracker-player-updates`` (data/player_total_updater.py).

Each pass (every ~30 s; immediately again while the event log has more):

1. every 5 min (or at once while an admin is waiting on the settings card):
   which clans are connected (services/guildtracker_link.py);
2. read the event log (services/guildtracker_events.py): voice points, name
   problems;
3. members marked dirty (claims, hides, main picks) -> recompute mains, push
   changed names (services/guildtracker_names.py);
4. full name syncs asked for (new connection, names clan moved, "Re-sync");
5. every 10 min: recompute mains for every linked clan and push what differs
   from what we last sent (membership changes from the WOM sync, renames);
6. once a day after 04:00 UTC: full reconcile of every names clan against
   GuildTracker's list, prune old voice piece ids.

No key configured -> the loop idles and never beats, so the dead-man check
stays quiet until the link is switched on. A GuildTracker outage shows up as
the client's breaker refusing calls; the pass records the error and the loop
tries again next time. Nothing here blocks intake or the bots.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

log = logging.getLogger("guildtracker.worker")

LINK_SYNC_EVERY = 300
MAINS_SWEEP_EVERY = 600
RECONCILE_HOUR_UTC = 4
NAMES_MOVED_PREFIX = "names_moved:"
NAMES_PROBE_PREFIX = "names_probe:"
NAMES_PROBE_EVERY = 1800
RECONCILE_DAY_KEY = "names_reconcile_day"
METRICS_PREFIX = "gt:voice:"


@dataclass
class WorkerState:
    last_link_sync: float = 0.0
    last_mains_sweep: float = 0.0
    stats: dict = field(default_factory=dict)


def _bump_metrics(voice: dict, now: datetime) -> None:
    try:
        from utils.redis import redis_client

        conn = getattr(redis_client, "client", None)
        if conn is None or not voice:
            return
        key = f"{METRICS_PREFIX}{now:%Y%m%d}"
        pipe = conn.pipeline(transaction=False)
        for k, v in voice.items():
            if v:
                pipe.hincrby(key, k, int(v))
        pipe.expire(key, 8 * 86400)
        pipe.execute()
    except Exception:
        pass


def _active_links(session):
    from db.models.guildtracker import GuildTrackerLink
    from services.guildtracker_link import link_enabled

    return [l for l in session.query(GuildTrackerLink).filter(GuildTrackerLink.connected.is_(True)).all()
            if link_enabled(l.group_id, session=session)]


def probe_names_off(session, link, now: datetime) -> bool:
    """In-game names were switched off on the server (``ign_off``). GuildTracker
    sends no event when a server turns them back on, so queue a full sync at
    most every 30 minutes to find out: it clears ``names_off_at`` on the first
    push that works, or leaves it set. True when a probe was queued."""
    from services.guildtracker_events import get_state, set_state

    if link.names_off_at is None or link.resync_requested_at is not None:
        return False
    key = f"{NAMES_PROBE_PREFIX}{link.group_id}"
    last = get_state(session, key)
    try:
        since = (now - datetime.fromisoformat(last)).total_seconds() if last else None
    except ValueError:
        since = None
    base = since if since is not None else (now - link.names_off_at).total_seconds()
    if base < NAMES_PROBE_EVERY:
        return False
    link.resync_requested_at = now
    set_state(session, key, now.isoformat(timespec="seconds"))
    return True


def mains_sweep(session, client, now: Optional[datetime] = None) -> dict:
    """Recompute mains for linked clans; push name differences vs what we sent."""
    from db.main_accounts import recompute_groups
    from services import guildtracker_names as names

    now = now or datetime.utcnow()
    links = _active_links(session)
    recompute_groups(session, [l.group_id for l in links])
    stats = names._empty_stats()
    for link in names._names_links(session, [l.group_id for l in links]):
        if link.names_off_at is not None:
            probe_names_off(session, link, now)
            continue
        if link.resync_requested_at is not None:
            continue
        desired = names.desired_for_group(session, link.group_id)
        sent = names.sent_state(session, link.group_id)
        puts, deletes = names.diff(desired, sent)
        try:
            for uid, want in puts:
                names._push_one(session, client, link, uid, want, stats)
            for uid in deletes:
                names._push_one(session, client, link, uid, None, stats)
        except names.StopLink:
            continue
    session.commit()
    return stats


def requested_full_syncs(session, client) -> dict:
    from db.models.guildtracker import GuildTrackerLink
    from services import guildtracker_names as names
    from services.guildtracker_events import get_state, set_state

    stats = names._empty_stats()
    wanted = session.query(GuildTrackerLink).filter(GuildTrackerLink.resync_requested_at.isnot(None),
                                                    GuildTrackerLink.connected.is_(True)).all()
    active = {l.group_id for l in names._names_links(session, [l.group_id for l in wanted])}
    for link in wanted:
        if link.group_id not in active:
            # Not a names clan (or flag off): nothing to sync; drop the request.
            link.resync_requested_at = None
            continue
        old = get_state(session, f"{NAMES_MOVED_PREFIX}{link.group_id}")
        if old:
            names.clear_old_names_clan(session, client, int(old), link)
            set_state(session, f"{NAMES_MOVED_PREFIX}{link.group_id}", "")
        names.full_sync(session, client, link, stats)
        session.commit()
    session.commit()
    return stats


def nightly(session, client, now: datetime) -> Optional[dict]:
    from services import guildtracker_names as names
    from services import voice_points
    from services.guildtracker_events import get_state, set_state
    from utils import deadman

    day = now.strftime("%Y-%m-%d")
    if now.hour < RECONCILE_HOUR_UTC or get_state(session, RECONCILE_DAY_KEY) == day:
        return None
    stats = names._empty_stats()
    links = names._names_links(session)
    for link in links:
        names.full_sync(session, client, link, stats, now)
        session.commit()
    voice_points.prune_pieces(session, now)
    set_state(session, RECONCILE_DAY_KEY, day)
    session.commit()
    deadman.beat("guildtracker_names_reconcile")
    return stats


def run_pass(session, client, state: WorkerState, now: Optional[datetime] = None,
             mono: Optional[float] = None) -> dict:
    """One pass. Returns stats; ``stats["has_more"]`` means call again now."""
    from services import guildtracker_names as names
    from services.guildtracker_events import read_pass
    from services.guildtracker_link import sync_links, take_link_check

    now = now or datetime.utcnow()
    mono = time.monotonic() if mono is None else mono
    out: dict = {}
    asked = take_link_check()
    if asked or mono - state.last_link_sync >= LINK_SYNC_EVERY or not state.last_link_sync:
        plan = sync_links(session, client, now)
        session.commit()
        state.last_link_sync = mono
        out["links"] = {"upserts": len(plan.upserts), "disconnected": len(plan.disconnect),
                        "new": len(plan.newly_connected)}
    ev = read_pass(session, client, now)
    _bump_metrics(ev.get("voice") or {}, now)
    out["events"] = ev
    due = names.pop_due_users()
    if due:
        out["dirty"] = names.push_users(session, client, due)
        session.commit()
    out["full"] = requested_full_syncs(session, client)
    if mono - state.last_mains_sweep >= MAINS_SWEEP_EVERY or not state.last_mains_sweep:
        out["sweep"] = mains_sweep(session, client, now)
        state.last_mains_sweep = mono
    nightly_stats = nightly(session, client, now)
    if nightly_stats is not None:
        out["nightly"] = nightly_stats
    out["has_more"] = ev.get("pages", 0) >= 20
    return out


LAST_PASS_KEY = "gt:worker:last"


def publish_last_pass(out: dict, client, now: Optional[datetime] = None) -> None:
    """What the status script shows: the last pass and this process's call
    counters (calls, 429s, retries, breaker trips). Never the key."""
    try:
        import json

        from utils.redis import redis_client

        conn = getattr(redis_client, "client", None)
        if conn is None:
            return
        payload = {"at": (now or datetime.utcnow()).isoformat(timespec="seconds"),
                   "pass": {k: v for k, v in out.items() if k != "has_more"},
                   "client": {**getattr(client, "stats", {}),
                              "breaker_trips": getattr(getattr(client, "breaker", None), "trips", 0)}}
        conn.set(LAST_PASS_KEY, json.dumps(payload, default=str), ex=7 * 86400)
    except Exception:
        pass


def run_pass_with_new_session(state: WorkerState) -> Optional[dict]:
    """Entry point for the player-updates loop (runs in a thread)."""
    from db.models.base import Session
    from utils import guildtracker as gt

    client = gt.client()
    if not client.configured:
        return None
    with Session() as session:
        try:
            out = run_pass(session, client, state)
        except Exception as exc:
            session.rollback()
            publish_last_pass({"error": f"{type(exc).__name__}: {exc}"[:300]}, client)
            raise
        publish_last_pass(out, client)
        return out
