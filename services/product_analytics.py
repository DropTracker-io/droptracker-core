"""Product analytics: which features get used, by whom, and whether clans stay.

Not a metrics system (status_metrics counts throughput) and not an audit log
(admin_audit records who changed what). This answers product questions:
how groups were created (``created_via``), which features they touch, and how
many of a month's new clans are still active N weeks later.

**Names are declared.** ``EVENTS`` lists every event name with a description;
``track()`` drops unknown names (and counts them) so a typo or a hostile beacon
cannot fill the table with junk. Client-sendable names are marked ``client``.

**Writes never block the caller.** ``track()`` is one RPUSH onto
``analytics:queue`` (capped at ``QUEUE_CAP``; past it, events are dropped and
counted rather than eating Redis). ``flush()`` moves batches into the
``analytics_events`` table (web180a); ``scripts/flush_analytics.py`` runs it
from a timer and prunes rows past ``RETENTION_DAYS``. Fail-open throughout.

No IP addresses, user agents or free text are stored. A signed-out visitor is
a random id the browser made (``anon_id``), only while the
``product_analytics_beacon`` flag is on for them.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

QUEUE_KEY = "analytics:queue"
DROPPED_KEY = "analytics:dropped"       # hash: reason -> count
QUEUE_CAP = 200_000
BATCH = 2_000
RETENTION_DAYS = 400
PROPS_MAX_BYTES = 1_000
SOURCES = ("server", "web", "bot", "plugin", "activity")


@dataclass(frozen=True)
class Event:
    name: str
    description: str
    client: bool = False      # the website beacon may send it


EVENTS: dict[str, Event] = {e.name: e for e in [
    # Website (beacon)
    Event("page_view", "A website page was shown. props: route (pattern, not the URL)", client=True),
    Event("feature_use", "A website feature was used. props: feature", client=True),
    # Server side
    Event("group_created", "A group was created. props: created_via"),
    Event("group_activity", "A group did something that counts as active today "
                            "(at most once per group per day). props: kind"),
    Event("event_created", "A clan event was created. props: kind, created_via"),
    Event("wrapped_viewed", "A Wrapped recap was opened. props: year, format"),
]}

# Website route patterns look like /groups/[slug]; cap what we keep.
ROUTE_MAX = 120


def _conn(r=None):
    if r is not None:
        return r if hasattr(r, "pipeline") else getattr(r, "client", r)
    try:
        from utils.redis import redis_client

        return redis_client.client
    except Exception:
        return None


def _drop(conn, reason: str) -> None:
    try:
        conn.hincrby(DROPPED_KEY, reason, 1)
    except Exception:
        pass


def _clean_props(props: Optional[dict]) -> Optional[str]:
    if not props:
        return None
    out = {}
    for k, v in props.items():
        if not isinstance(k, str) or len(k) > 40:
            continue
        if isinstance(v, bool) or v is None or isinstance(v, (int, float)):
            out[k] = v
        elif isinstance(v, str):
            out[k] = v[:ROUTE_MAX]
    if not out:
        return None
    raw = json.dumps(out, separators=(",", ":"), sort_keys=True)
    return raw if len(raw) <= PROPS_MAX_BYTES else None


def build(name: str, *, user_id: Optional[int] = None, group_id: Optional[int] = None,
          anon_id: Optional[str] = None, source: str = "server",
          props: Optional[dict] = None, ts: Optional[float] = None) -> Optional[dict]:
    """The queued record, or None if it is not acceptable."""
    if name not in EVENTS or source not in SOURCES:
        return None
    if anon_id is not None:
        anon_id = str(anon_id)
        if len(anon_id) != 32 or any(c not in "0123456789abcdef" for c in anon_id):
            anon_id = None
    return {
        "n": name,
        "t": int(ts if ts is not None else time.time()),
        # user_id 0 is a real account: keep it.
        "u": int(user_id) if user_id is not None else None,
        "g": int(group_id) if group_id is not None else None,
        "a": anon_id,
        "s": source,
        "p": _clean_props(props),
    }


def track(name: str, *, r=None, **kw) -> bool:
    """Queue one event. Never raises; returns whether it was queued."""
    conn = _conn(r)
    if conn is None:
        return False
    try:
        rec = build(name, **kw)
        if rec is None:
            _drop(conn, "unknown" if name not in EVENTS else "invalid")
            return False
        n = conn.rpush(QUEUE_KEY, json.dumps(rec, separators=(",", ":")))
        if n > QUEUE_CAP:
            conn.rpop(QUEUE_KEY)
            _drop(conn, "queue_full")
            return False
        return True
    except Exception:
        return False


_seen_today: set = set()
_seen_day = ""


def track_daily(name: str, *, group_id: int, kind: str, r=None, **kw) -> bool:
    """``track`` at most once per (name, group, UTC day). For "active today".

    Cheap enough for the drop path: after the first call per group per day a
    process answers from memory; across processes a SET NX decides.
    """
    global _seen_day
    day = datetime.utcnow().strftime("%Y%m%d")
    if day != _seen_day:
        _seen_today.clear()
        _seen_day = day
    memo = (name, int(group_id))
    if memo in _seen_today:
        return False
    _seen_today.add(memo)
    conn = _conn(r)
    if conn is None:
        return False
    try:
        if not conn.set(f"analytics:once:{name}:{int(group_id)}:{day}", 1, nx=True, ex=2 * 86400):
            return False
    except Exception:
        return False
    return track(name, r=conn, group_id=group_id, props={"kind": kind}, **kw)


# --------------------------------------------------------------------------- #
# Flush
# --------------------------------------------------------------------------- #

def _take(conn, n: int) -> list[bytes]:
    pipe = conn.pipeline(transaction=True)
    pipe.lrange(QUEUE_KEY, 0, n - 1)
    pipe.ltrim(QUEUE_KEY, n, -1)
    items, _ = pipe.execute()
    return items or []


def rows_from(items) -> list[dict]:
    rows = []
    for raw in items:
        try:
            rec = json.loads(raw)
            if rec.get("n") not in EVENTS:
                continue
            rows.append({
                "ts": datetime.utcfromtimestamp(int(rec["t"])),
                "name": rec["n"],
                "user_id": rec.get("u"),
                "group_id": rec.get("g"),
                "anon_id": rec.get("a"),
                "source": rec.get("s") or "server",
                "props": rec.get("p"),
            })
        except (TypeError, ValueError, KeyError):
            continue
    return rows


def flush(session, *, r=None, max_batches: int = 50) -> int:
    """Move queued events into ``analytics_events``. Returns rows written.

    A batch is taken off the queue before the insert; if the insert fails the
    batch goes back on the front, so an outage delays events rather than
    losing them (past ``QUEUE_CAP`` the newest are dropped instead).
    """
    from sqlalchemy import insert

    from db.models.product_analytics import AnalyticsEvent

    conn = _conn(r)
    if conn is None:
        return 0
    written = 0
    for _ in range(max_batches):
        items = _take(conn, BATCH)
        if not items:
            break
        rows = rows_from(items)
        try:
            if rows:
                session.execute(insert(AnalyticsEvent), rows)
                session.commit()
        except Exception:
            session.rollback()
            try:
                conn.lpush(QUEUE_KEY, *reversed(items))
            except Exception:
                pass
            raise
        written += len(rows)
        if len(items) < BATCH:
            break
    return written


def prune(session, *, now: Optional[datetime] = None, limit: int = 50_000) -> int:
    from sqlalchemy import text

    cutoff = (now or datetime.utcnow()) - timedelta(days=RETENTION_DAYS)
    res = session.execute(text("DELETE FROM analytics_events WHERE ts < :c LIMIT :n"),
                          {"c": cutoff, "n": limit})
    session.commit()
    return int(res.rowcount or 0)


# --------------------------------------------------------------------------- #
# Reports (the admin dashboard)
# --------------------------------------------------------------------------- #

def cohort_retention(rows, *, weeks: int = 8) -> list[dict]:
    """Weekly group retention by signup month.

    ``rows`` are (group_id, created: date, active_day: date) for every day a
    group was active. A group is retained in week N if it was active on any
    day in [created + 7N, created + 7N + 7). Returns one dict per cohort month,
    oldest first: {cohort, groups, retained: [share week 0..weeks-1]}; weeks
    that have not happened yet for the whole cohort are None.
    """
    from collections import defaultdict
    from datetime import date

    created: dict[int, date] = {}
    active: dict[int, set[int]] = defaultdict(set)
    for gid, made, day in rows:
        created[gid] = made
        if day is not None and day >= made:
            active[gid].add((day - made).days // 7)
    today = date.today()
    cohorts: dict[str, list[int]] = defaultdict(list)
    for gid, made in created.items():
        cohorts[made.strftime("%Y-%m")].append(gid)
    out = []
    for month in sorted(cohorts):
        gids = cohorts[month]
        youngest = max(created[g] for g in gids)
        shares = []
        for w in range(weeks):
            if (today - youngest).days < 7 * (w + 1):
                shares.append(None)
                continue
            kept = sum(1 for g in gids if w in active[g])
            shares.append(round(kept / len(gids), 3))
        out.append({"cohort": month, "groups": len(gids), "retained": shares})
    return out
