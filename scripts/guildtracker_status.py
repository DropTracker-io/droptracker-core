"""GuildTracker link status (dev-tracker #47 t510). Read-only.

    venv/bin/python -m scripts.guildtracker_status            # everything
    venv/bin/python -m scripts.guildtracker_status --no-call  # skip the GET /app check

Shows: whether the key works (GET /app, one call; never prints the key),
connected clans and each server's names clan, the event-log cursor and how
long since the last good poll, last error per clan, open name problems,
pending name pushes, voice pieces handled/dropped today, and the worker's
last pass with its call counters (calls, 429s, retries, breaker trips).
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime


def _redis():
    try:
        from utils.redis import redis_client

        return getattr(redis_client, "client", None)
    except Exception:
        return None


def _s(v):
    return v.decode() if isinstance(v, bytes) else v


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--no-call", action="store_true", help="don't call GuildTracker")
    args = ap.parse_args(argv)

    from pathlib import Path

    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    from utils import guildtracker as gt

    client = gt.client()
    print("== Key")
    if not client.configured:
        print("  not configured (GUILDTRACKER_API_KEY empty): the link loop idles")
    elif args.no_call:
        print("  configured (not checked)")
    else:
        try:
            me = client.whoami()
            print(f"  OK: {me.get('name')} (id {me.get('id')}), scopes {', '.join(me.get('scopes') or [])}")
        except gt.GuildTrackerError as exc:
            print(f"  FAILED: HTTP {exc.status} {exc.code or ''} {exc.message}")

    from sqlalchemy import text

    from db.models.base import Session
    from services.guildtracker_events import CURSOR_KEY, POLLED_KEY, get_state
    from services.guildtracker_link import link_enabled

    with Session() as s:
        print("\n== Clans")
        rows = s.execute(text(
            "SELECT l.group_id, g.group_name, l.guild_id, l.connected, l.scopes, l.names_source, "
            "l.names_off_at, l.last_full_sync_at, l.resync_requested_at, l.last_error, l.connected_at "
            "FROM guildtracker_links l LEFT JOIN `groups` g ON g.group_id = l.group_id "
            "ORDER BY l.guild_id, l.group_id")).fetchall()
        if not rows:
            print("  none yet")
        for r in rows:
            flag = "flag on" if link_enabled(r[0], session=s) else "flag OFF"
            state = "connected" if r[3] else "disconnected"
            names = " NAMES CLAN" if r[5] else ""
            off = " (names switched off on the server)" if r[6] else ""
            print(f"  #{r[0]} {r[1]!s:<30} server {r[2]}  {state}, {flag}{names}{off}")
            print(f"      scopes: {r[4] or '-'}; since {r[10]}; last full sync {r[7] or '-'}"
                  f"{'; resync queued' if r[8] else ''}")
            if r[9]:
                print(f"      last error: {r[9]}")

        print("\n== Event log")
        cursor = get_state(s, CURSOR_KEY, "0")
        polled = get_state(s, POLLED_KEY)
        lag = ""
        if polled:
            try:
                lag = f" ({int((datetime.utcnow() - datetime.fromisoformat(polled)).total_seconds())}s ago)"
            except ValueError:
                pass
        print(f"  cursor {cursor}; last good poll {polled or 'never'}{lag}")

        print("\n== Name problems (open)")
        issues = s.execute(text(
            "SELECT group_id, kind, COUNT(*) FROM guildtracker_name_issues GROUP BY group_id, kind "
            "ORDER BY group_id, kind")).fetchall()
        print("  none" if not issues else "\n".join(f"  #{g} {k}: {n}" for g, k, n in issues))
        sent = s.execute(text("SELECT group_id, COUNT(*) FROM guildtracker_name_state GROUP BY group_id")).fetchall()
        for g, n in sent:
            print(f"  #{g}: {n} members' names set by us")

    conn = _redis()
    print("\n== Queue and today")
    if conn is None:
        print("  Redis unavailable")
        return 0
    from services.guildtracker_names import pending_count
    from services.guildtracker_worker import LAST_PASS_KEY, METRICS_PREFIX

    print(f"  members waiting for a name push: {pending_count(conn)}")
    today = conn.hgetall(f"{METRICS_PREFIX}{datetime.utcnow():%Y%m%d}") or {}
    today = {_s(k): int(_s(v)) for k, v in today.items()}
    print(f"  voice today: {json.dumps(today, sort_keys=True) if today else 'nothing yet'}")
    last = conn.get(LAST_PASS_KEY)
    print("\n== Last worker pass")
    print("  " + (json.dumps(json.loads(_s(last)), indent=2, default=str).replace("\n", "\n  ") if last else "none"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
