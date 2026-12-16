"""Product analytics over HTTP (services/product_analytics.py).

  POST /api/v1/analytics/beacon     the website's batched page views / feature use
  GET  /api/v1/admin/analytics      superadmin report: event counts, sign-up paths,
                                    weekly retention by signup month

The beacon only accepts names declared ``client`` in ``EVENTS`` and only while
the ``product_analytics_beacon`` flag is on for the viewer; otherwise it
answers 204 and stores nothing, so the website never has to care.
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta

from quart import Blueprint, jsonify, request

from web_api.common import abort_problem, db_session, private_no_store
from web_api.deps import current_user_id, is_superadmin, load_user, optional_user_id

product_analytics_bp = Blueprint("v1_product_analytics", __name__)

BEACON_MAX_EVENTS = 20
BEACON_PER_MINUTE = 120     # per signed-in user or anon id
BEACON_GLOBAL_PER_MINUTE = 20_000


def _pa():
    from services import product_analytics

    return product_analytics


def _rc():
    from web_api.common import _rc as rc

    return rc()


def _over_budget(conn, who: str, n: int) -> bool:
    """Fixed one-minute windows. Fails open (a Redis error allows)."""
    try:
        window = int(time.time()) // 60
        pipe = conn.pipeline()
        for key in (f"analytics:rate:{who}:{window}", f"analytics:rate:all:{window}"):
            pipe.incrby(key, n)
            pipe.expire(key, 120)
        mine, _, everyone, _ = pipe.execute()
        return int(mine) > BEACON_PER_MINUTE or int(everyone) > BEACON_GLOBAL_PER_MINUTE
    except Exception:
        return False


def _empty(state: str | None = None):
    # X-Analytics tells the website "off" (stop for this visit) or "on" (a
    # signed-out visitor may now keep an anonymous id).
    return "", 204, ({"X-Analytics": state} if state else {})


def _beacon_on(uid, gid) -> bool:
    """The product_analytics_beacon flag for this viewer. Reads the cached
    flag snapshot first; only a flag that is on for staff costs a user lookup."""
    from services import feature_flags as ff

    key = "product_analytics_beacon"
    groups = [gid] if gid is not None else []
    state = ff.snapshot().get(key)
    on, _ = ff.evaluate(key, state, user_id=uid, group_ids=groups)
    if on or uid is None or state is None or not state.staff:
        return on
    with db_session() as s:
        return is_superadmin(load_user(s, uid))


@product_analytics_bp.post("/analytics/beacon")
async def beacon():
    # sendBeacon posts text/plain; accept any content type.
    try:
        body = json.loads((await request.get_data(as_text=True)) or "{}")
    except (TypeError, ValueError):
        return _empty()
    if not isinstance(body, dict):
        return _empty()
    events = body.get("events")
    if not isinstance(events, list) or not events:
        return _empty()
    events = events[:BEACON_MAX_EVENTS]

    pa = _pa()
    uid = optional_user_id()
    raw_group = body.get("group_id")
    gid = raw_group if isinstance(raw_group, int) and not isinstance(raw_group, bool) else None
    if not await asyncio.to_thread(_beacon_on, uid, gid):
        return _empty("off")
    anon = pa.build("page_view", anon_id=body.get("anon_id"))["a"] if uid is None else None
    if uid is None and anon is None:
        return _empty("on")      # no id yet: the browser makes one and sends next time
    conn = _rc()
    if conn is None or _over_budget(conn, f"u{uid}" if uid is not None else f"a{anon}", len(events)):
        return _empty("on")

    now = time.time()
    for ev in events:
        if not isinstance(ev, dict):
            continue
        name = ev.get("name")
        spec = pa.EVENTS.get(name) if isinstance(name, str) else None
        if spec is None or not spec.client:
            continue
        props = ev.get("props") if isinstance(ev.get("props"), dict) else {}
        pa.track(name, r=conn, user_id=uid, anon_id=anon, group_id=gid,
                 source="web", props=props, ts=now)
    return _empty("on")


# --------------------------------------------------------------------------- #
# Admin report
# --------------------------------------------------------------------------- #

def _report(s, days: int) -> dict:
    from sqlalchemy import text

    pa = _pa()
    since = datetime.utcnow() - timedelta(days=days)
    daily = [
        {"day": str(d), "name": n, "count": int(c)}
        for d, n, c in s.execute(text(
            "SELECT DATE(ts), name, COUNT(*) FROM analytics_events WHERE ts >= :since "
            "GROUP BY DATE(ts), name ORDER BY DATE(ts)"), {"since": since}).all()
    ]
    top = {}
    for name, key in (("page_view", "route"), ("feature_use", "feature")):
        rows = s.execute(text(
            "SELECT JSON_UNQUOTE(JSON_EXTRACT(props, :path)) AS k, COUNT(*) AS c, "
            "COUNT(DISTINCT COALESCE(CAST(user_id AS CHAR), anon_id)) AS people "
            "FROM analytics_events WHERE name = :n AND ts >= :since "
            "GROUP BY k ORDER BY c DESC LIMIT 25"),
            {"path": f"$.{key}", "n": name, "since": since}).all()
        top[name] = [{"key": k, "count": int(c), "people": int(p)} for k, c, p in rows if k]
    # Sign-up paths come from groups.created_via (web138a), so history is real.
    created_via = [
        {"month": m, "via": v or "unknown", "groups": int(c)}
        for m, v, c in s.execute(text(
            "SELECT DATE_FORMAT(date_added, '%Y-%m') AS m, created_via, COUNT(*) "
            "FROM `groups` WHERE date_added >= :since12 GROUP BY m, created_via ORDER BY m"),
            {"since12": datetime.utcnow() - timedelta(days=365)}).all()
    ]
    # Retention needs group_activity, which starts when analytics does.
    first = s.execute(text(
        "SELECT MIN(ts) FROM analytics_events WHERE name = 'group_activity'")).scalar()
    retention = []
    if first is not None:
        rows = s.execute(text(
            "SELECT g.group_id, DATE(g.date_added), DATE(a.ts) "
            "FROM `groups` g LEFT JOIN analytics_events a "
            "  ON a.group_id = g.group_id AND a.name = 'group_activity' "
            "WHERE g.date_added >= :first"), {"first": first}).all()
        retention = pa.cohort_retention(rows)
    dropped = {}
    conn = _rc()
    if conn is not None:
        try:
            dropped = {(k.decode() if isinstance(k, bytes) else k): int(v)
                       for k, v in (conn.hgetall(pa.DROPPED_KEY) or {}).items()}
            queued = int(conn.llen(pa.QUEUE_KEY))
        except Exception:
            queued = None
    else:
        queued = None
    return {
        "days": days,
        "since": since.isoformat(),
        "tracking_since": first.isoformat() if first else None,
        "daily": daily,
        "top": top,
        "created_via": created_via,
        "retention": retention,
        "queue": {"queued": queued, "dropped": dropped},
        "events": [{"name": e.name, "description": e.description, "client": e.client}
                   for e in pa.EVENTS.values()],
    }


@product_analytics_bp.get("/admin/analytics")
async def admin_report():
    uid = current_user_id()
    try:
        days = max(1, min(180, int(request.args.get("days", 30))))
    except ValueError:
        abort_problem(400, "days must be a number")

    def _load():
        with db_session() as s:
            if not is_superadmin(load_user(s, uid)):
                abort_problem(403, "Forbidden", "Site staff access is required.",
                              extra={"code": "staff_required"})
            return _report(s, days)

    return private_no_store(jsonify(await asyncio.to_thread(_load)))
