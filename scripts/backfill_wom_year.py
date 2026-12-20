"""Backfill a year of Wise Old Man skill gains for clans, gently.

What Wrapped needs from WOM (XP gained, skills trained, levels, new 99s,
who maxed) is the monthly ``bulk-gained`` harvest that recap cards already
store in ``recap_wom_gains`` (services/recap_ehb.py). Months before that
harvest stored full metrics (web154a, 2026-09) hold EHB only or nothing, so a
year view has holes. This fills them.

**Cost model.** ``GET /groups/:id/bulk-gained`` answers for a whole clan, every
metric, in one request. A month is the finest window worth storing: gains are
stored per player per month and summed for any longer view, and a finer split
would multiply calls without adding anything a story says. So one clan costs
at most one call per closed month of the year (12), plus one
``bulk-hiscores`` call for current levels (who is maxed). Months that already
hold metrics are skipped, which is most of September onward.

**Why so careful.** WOM's developers have asked us to cut volume twice (2026-07
and 2026-11-07). Every call here goes through the shared limiter in
utils/wiseoldman.py, and on top of it:

* ``--sleep`` seconds between calls (default 30),
* ``--max-calls`` per run (default 40),
* ``--daily-cap`` across runs per UTC day (Redis counter, default 450),
* clans in WOM's 404 backoff are skipped,
* a month already fetched by this script is not fetched again for 60 days,
  even when WOM had little for it (players WOM never snapshotted in a month
  have no gains to give; asking again doesn't change that).

A month is refetched when its stored coverage is implausibly thin: under
``THIN_SHARE`` of the clan's best month. The recap harvest of 2026-11 for
Realists matched 2 members against ~275 in October, which is a failed fetch
recorded as a finished one.

The current month is never fetched: a partial month stored under its period
would read as complete to every later harvest. Year-end stories show skills
through the last closed month.

Usage
-----
    # what would be fetched for Realists (no WOM calls)
    python -m scripts.backfill_wom_year --group 7

    # do it
    python -m scripts.backfill_wom_year --group 7 --apply

    # the long-running pass over every active WOM-linked clan
    python -m scripts.backfill_wom_year --all-active --apply --daily-cap 450
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import bindparam, text  # noqa: E402

THIN_SHARE = 0.2            # under this share of the clan's best month = thin
THIN_MIN = 5                # ... and never "thin" when the best month is tiny
DONE_TTL = 60 * 86400       # this script's own "already fetched" marker
DONE_PREFIX = "wom:backfill:done:"
DAILY_PREFIX = "wom:backfill:calls:"
SCOPE_HISCORES = "wom_hiscores"     # recap_snapshots: {player_id: entry}
MIN_ACTIVE = 3              # --all-active skips clans with fewer active members


def closed_months(year: int, today: date | None = None) -> list[str]:
    today = today or date.today()
    last = 12 if today.year > year else today.month - 1
    return [f"{year}-{m:02d}" for m in range(1, max(0, last) + 1)]


def months_to_fetch(coverage: dict[str, int], months: list[str],
                    done: set[str]) -> list[str]:
    """Months with no metrics, or thin next to the clan's best month, that
    this script hasn't already fetched."""
    best = max([coverage.get(p, 0) for p in months] or [0])
    out = []
    for p in months:
        if p in done:
            continue
        have = coverage.get(p, 0)
        if have == 0 or (best >= THIN_MIN and have < best * THIN_SHARE):
            out.append(p)
    return out


def _coverage(session, roster: list[int], months: list[str]) -> dict[str, int]:
    if not roster or not months:
        return {}
    rows = session.execute(
        text("SELECT period, COUNT(*) FROM recap_wom_gains "
             "WHERE player_id IN :ids AND period IN :ps AND metrics IS NOT NULL "
             "  AND metrics <> '{}' GROUP BY period")
        .bindparams(bindparam("ids", expanding=True), bindparam("ps", expanding=True)),
        {"ids": roster, "ps": months}).fetchall()
    return {p: int(c) for p, c in rows}


def _candidates(session, year: int, explicit: list[int]) -> list[tuple[int, int]]:
    """``[(group_id, wom_id)]``: the named clans, or every WOM-linked clan with
    a monthly recap card lately, busiest first (drops over the last three
    closed months)."""
    if explicit:
        rows = session.execute(
            text("SELECT group_id, wom_id FROM `groups` WHERE group_id IN :g "
                 "AND wom_id IS NOT NULL AND wom_id > 0")
            .bindparams(bindparam("g", expanding=True)), {"g": explicit}).fetchall()
        order = {g: i for i, g in enumerate(explicit)}
        return sorted(((int(g), int(w)) for g, w in rows), key=lambda r: order[r[0]])
    # Busiest first: drops tracked over the clan's last three monthly recaps,
    # so the clans that use DropTracker most are filled before the rest.
    # Clans with almost nobody active are left out.
    last = closed_months(year)[-3:]
    if not last:
        return []
    rows = session.execute(
        text("SELECT g.group_id, g.wom_id, "
             "  SUM(CAST(JSON_VALUE(r.payload, '$.totals.drops') AS UNSIGNED)) AS drops, "
             "  MAX(CAST(JSON_VALUE(r.payload, '$.totals.members_active') AS UNSIGNED)) AS active "
             "FROM recap_snapshots r JOIN `groups` g ON g.group_id = r.subject_id "
             "WHERE r.scope = 'group' AND r.period IN :ps AND g.wom_id IS NOT NULL AND g.wom_id > 0 "
             "GROUP BY g.group_id, g.wom_id HAVING active >= :min_active "
             "ORDER BY drops DESC, g.group_id")
        .bindparams(bindparam("ps", expanding=True)),
        {"ps": last, "min_active": MIN_ACTIVE}).fetchall()
    return [(int(g), int(w)) for g, w, _d, _a in rows]


class Budget:
    """Per-run and per-day call ceilings, and the pause between calls."""

    def __init__(self, conn, max_calls: int, daily_cap: int, sleep: float):
        self.conn, self.max_calls, self.daily_cap, self.sleep = conn, max_calls, daily_cap, sleep
        self.used = 0
        self._last = 0.0

    def _day_key(self) -> str:
        return f"{DAILY_PREFIX}{datetime.utcnow():%Y-%m-%d}"

    def today(self) -> int:
        try:
            return int(self.conn.get(self._day_key()) or 0)
        except Exception:
            return self.daily_cap  # can't count: act as if spent

    def left(self) -> bool:
        return self.used < self.max_calls and self.today() < self.daily_cap

    async def spend(self) -> None:
        wait = self._last + self.sleep - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._last = time.monotonic()
        self.used += 1
        try:
            key = self._day_key()
            if self.conn.incr(key) == 1:
                self.conn.expire(key, 2 * 86400)
        except Exception:
            pass


async def run(args) -> int:
    from db import Session
    from services import recap
    from services import recap_ehb as rh
    from utils.redis import redis_client
    from utils.wiseoldman import close_client, get_group_bulk_gained

    conn = redis_client.client
    budget = Budget(conn, args.max_calls, args.daily_cap, args.sleep)
    months = closed_months(args.year)
    s = Session()
    stats = {"gained_calls": 0, "hiscore_calls": 0, "rows": 0, "groups": 0, "skipped_404": 0}
    try:
        groups = _candidates(s, args.year, args.group)
        print(f"backfill {args.year}: {len(groups)} clan(s), months {months[0]}..{months[-1]}, "
              f"today {budget.today()}/{args.daily_cap} calls used"
              f"{'' if args.apply else ' (dry run: no WOM calls)'}")
        for gid, wom_id in groups:
            if conn.exists(f"wom:group404:{wom_id}") or conn.exists(f"wom:group404:{gid}"):
                stats["skipped_404"] += 1
                continue
            by_wom, by_name = rh._roster_maps(s, gid)
            roster = sorted(set(by_wom.values()) | set(by_name.values()))
            if not roster:
                continue
            done = {p for p in months if conn.exists(f"{DONE_PREFIX}{gid}:{p}")}
            cov = _coverage(s, roster, months)
            todo = months_to_fetch(cov, months, done)
            need_hiscores = recap.load_snapshot(s, SCOPE_HISCORES, gid, str(args.year)) is None
            plan = ", ".join(f"{p}({cov.get(p, 0)})" for p in todo) or "nothing"
            print(f"  group {gid} (wom {wom_id}, {len(roster)} members): fetch {plan}"
                  f"{' + hiscores' if need_hiscores else ''}")
            if not args.apply or not (todo or need_hiscores):
                continue
            stats["groups"] += 1
            for period in todo:
                if not budget.left():
                    print("  budget reached; the next run continues from here")
                    return _report(stats, budget)
                await budget.spend()
                start, end = rh._month_window(period)
                rows = await get_group_bulk_gained(wom_id, start, end)
                stats["gained_calls"] += 1
                if rows is None:
                    print(f"    {period}: WOM gave no answer (limiter or fault); left for the next run")
                    continue
                written = rh._write_gains(s, rh.match_metric_rows(rows, by_wom, by_name),
                                          period, rh.SOURCE_BULK)
                stats["rows"] += written
                conn.set(f"{DONE_PREFIX}{gid}:{period}", "1", ex=DONE_TTL)
                print(f"    {period}: {len(rows)} WOM rows, {written} members stored")
            if need_hiscores:
                if not budget.left():
                    print("  budget reached; the next run continues from here")
                    return _report(stats, budget)
                await budget.spend()
                levels = await rh.group_hiscores(gid)
                stats["hiscore_calls"] += 1
                if levels:
                    recap.save_snapshot(s, SCOPE_HISCORES, gid, str(args.year), {
                        "fetched_at": datetime.utcnow().isoformat(timespec="seconds"),
                        "players": {str(k): {"skills": v.get("skills", {})} for k, v in levels.items()},
                    })
                    s.commit()
                    print(f"    hiscores: {len(levels)} members stored")
    finally:
        s.rollback()
        s.close()
        try:
            await close_client()
        except Exception:
            pass
    return _report(stats, budget)


def _report(stats: dict, budget: Budget) -> int:
    print("done: " + json.dumps(stats) + f"; WOM calls today {budget.today()}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--year", type=int, default=date.today().year)
    ap.add_argument("--group", type=int, action="append", default=[])
    ap.add_argument("--all-active", action="store_true",
                    help="every WOM-linked clan with a monthly card this year")
    ap.add_argument("--sleep", type=float, default=30.0, help="seconds between WOM calls")
    ap.add_argument("--max-calls", type=int, default=40, help="WOM calls this run")
    ap.add_argument("--daily-cap", type=int, default=450, help="WOM calls per UTC day, all runs")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    if not args.group and not args.all_active:
        ap.error("name clans with --group, or pass --all-active")
    try:
        os.nice(10)
    except OSError:
        pass
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
