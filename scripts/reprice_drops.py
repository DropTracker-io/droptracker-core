#!/usr/bin/env python3
"""
Set the stored GP value of a group's drops from one source to given prices.

Why this exists
---------------
Frontier PvM (group 190) asked on 2026-11-20 for every Fractured Archive
unique its members had obtained to be re-valued at that day's prices: the
raid's uniques were logged at release-week prices (an Obligator at 3.1B, a
Horn of Bran at 1.5B) that the market then walked back. The points half of
the request is ``scripts/reprice_drop_points.py``; this is the loot half.

What it changes
---------------
Every drop of a ``--price``d item from ``--npc`` held by a CURRENT member of
``--group`` gets ``drops.value`` = that price. A drop row is global, so the
new value shows everywhere the player appears (their other clans, the global
boards), not only in the group that asked.

Then, in order, everything that had the old value baked in:

1. ``player_{item,npc}_hourly_totals``: the exact (player, item|npc, hour)
   cells those drops sit in are re-folded (absolute upsert).
2. Redis player totals and player boards: ``force_update_player`` per player.
3. Per-NPC boards ``leaderboard[:group:{gid}]:npc:{npc}[:{YYYYMM}]``: absolute
   ZADD of ``SUM(value*quantity)`` over the player's visible drops from the NPC.
4. ``gleaderboard:{YYYYMM}`` for CLOSED months only, and only for a group whose
   published total equalled the plain member-sum before the change (which
   proves that group's number has no exclusions or split adjustments in it).
   The month in progress is left to the lootboard generator.

Not touched: Discord messages already posted, recap snapshots already made,
event scoring, split credits (the script stops if any ``drop_splits`` row
references one of the drops).

Usage
-----
    ./venv/bin/python -m scripts.reprice_drops --group 190 --npc 900006 \
        --price 34717=2346899997 --price 34679=182886795            # dry run
    ... --apply

``--apply`` first saves every drop's previous value to a JSON file (printed;
``--backup`` to choose it). Idempotent: drops already at the price are skipped,
and steps 1-3 converge to database truth, so a re-run finishes an interrupted
one. ``--rebuild-only`` re-runs steps 1-3 for the whole drop set without
needing a value change.
"""
import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(REPO_ROOT, ".env"))

from sqlalchemy import bindparam, create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402


def _maint_session():
    """Own engine with a long read timeout (the app engine caps reads at 30s)."""
    engine = create_engine(
        f"mysql+pymysql://{os.getenv('DB_USER')}:{os.getenv('DB_PASS')}@localhost:3306/data",
        pool_size=1, max_overflow=1, pool_pre_ping=True,
        connect_args={"connect_timeout": 10, "read_timeout": 900, "write_timeout": 60,
                      "charset": "utf8mb4"},
    )
    return sessionmaker(bind=engine)()


def _member_sum(conn, part: int, gid: int) -> int:
    return int(sum(s for _, s in conn.zrange(f"leaderboard:{part}:group:{gid}", 0, -1,
                                              withscores=True)))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--group", type=int, required=True)
    ap.add_argument("--npc", type=int, required=True)
    ap.add_argument("--price", action="append", required=True, metavar="ITEM_ID=GP")
    ap.add_argument("--backup")
    ap.add_argument("--rebuild-only", action="store_true")
    ap.add_argument("--apply", action="store_true", help="write (default is a dry run)")
    args = ap.parse_args(argv)

    from scripts.backfill_ge_403_zero_values import (
        _REFOLD_ITEM_CELL_SQL,
        _REFOLD_NPC_CELL_SQL,
        _partition_of,
    )
    from services.redis_updates import RedisLootTracker, force_update_player
    from utils.redis import redis_client

    conn = redis_client.client
    gid, npc_id = args.group, args.npc
    prices = {int(k): int(v) for k, v in (p.split("=") for p in args.price)}
    if any(v <= 0 for v in prices.values()):
        sys.exit("prices must be positive")
    db = _maint_session()

    rows = db.execute(text(
        "SELECT d.drop_id, d.player_id, d.item_id, d.quantity, d.value, d.date_added, "
        "       d.hidden, p.player_name, i.item_name "
        "FROM drops d FORCE INDEX (ix_drops_npc_id) "
        "JOIN players p ON p.player_id = d.player_id "
        "JOIN items i ON i.item_id = d.item_id "
        "WHERE d.npc_id = :npc AND d.item_id IN :items "
        "  AND d.player_id IN (SELECT player_id FROM user_group_association WHERE group_id = :gid) "
        "ORDER BY d.drop_id"
    ).bindparams(bindparam("items", expanding=True)),
        {"npc": npc_id, "gid": gid, "items": sorted(prices)}).fetchall()
    if not rows:
        print("No matching drops.")
        return 0

    drop_ids = [int(r.drop_id) for r in rows]
    splits = db.execute(text("SELECT COUNT(*) FROM drop_splits WHERE drop_id IN :ids")
                        .bindparams(bindparam("ids", expanding=True)), {"ids": drop_ids}).scalar()
    if splits:
        sys.exit(f"{splits} drop_splits rows reference these drops; split credits would "
                 f"be left at the old value. Handle them first.")

    changed = [r for r in rows if int(r.value) != prices[int(r.item_id)]]
    players = sorted({int(r.player_id) for r in rows})
    memberships = defaultdict(set)
    for pid, g in db.execute(text(
            "SELECT player_id, group_id FROM user_group_association WHERE player_id IN :ids"
    ).bindparams(bindparam("ids", expanding=True)), {"ids": players}).fetchall():
        memberships[int(pid)].add(int(g))
    groups = sorted({g for gs in memberships.values() for g in gs})
    parts = sorted({_partition_of(r.date_added) for r in rows})
    now_part = int(datetime.utcnow().strftime("%Y%m"))

    print(f"{'APPLY' if args.apply else 'DRY RUN'}: group {gid}, npc {npc_id}: "
          f"{len(rows)} drops, {len(players)} players, {len(changed)} to change "
          f"(months {parts}; also visible in groups {groups})\n")
    by_item = defaultdict(list)
    for r in rows:
        by_item[int(r.item_id)].append(r)
    grand_old = grand_new = 0
    for item_id, item_rows in sorted(by_item.items(), key=lambda kv: -prices[kv[0]]):
        old = sum(int(r.value) * int(r.quantity) for r in item_rows)
        new = sum(prices[item_id] * int(r.quantity) for r in item_rows)
        grand_old += old
        grand_new += new
        vals = [int(r.value) for r in item_rows]
        print(f"  {item_rows[0].item_name:<26} {len(item_rows):>3} drops  stored "
              f"{min(vals):,} .. {max(vals):,}  ->  {prices[item_id]:,}   "
              f"({old:,} -> {new:,})")
    print(f"\n  total {grand_old:,} -> {grand_new:,} gp ({grand_new - grand_old:+,})")
    per_part = defaultdict(int)
    per_player = defaultdict(int)
    for r in rows:
        delta = (prices[int(r.item_id)] - int(r.value)) * int(r.quantity)
        per_part[_partition_of(r.date_added)] += delta
        per_player[r.player_name] += delta
    for part in parts:
        print(f"  month {part}: {per_part[part]:+,} gp")
    print("\n  largest changes per player:")
    for name, delta in sorted(per_player.items(), key=lambda kv: kv[1])[:8]:
        print(f"    {name:<16} {delta:+,}")

    # gleaderboard preconditions, read BEFORE anything is written.
    gl_plan = {}
    for part in parts:
        for g in groups:
            published = conn.zscore(f"gleaderboard:{part}", g)
            before = _member_sum(conn, part, g)
            exact = published is not None and int(published) == before
            gl_plan[(part, g)] = (None if published is None else int(published), before, exact)
    print("\n  gleaderboard (published vs member-sum before the change):")
    for (part, g), (published, before, exact) in sorted(gl_plan.items()):
        if part >= now_part:
            verdict = "month in progress: left to the lootboard generator"
        elif exact:
            verdict = "exact: will be set to the new member-sum"
        else:
            verdict = "differs: left alone"
        print(f"    {part} group {g}: published {published} member-sum {before} -> {verdict}")

    if not args.apply:
        print("\nRe-run with --apply to write.")
        return 0

    # 0. Backup, then the authoritative column.
    if changed:
        backup_path = args.backup or os.path.join(
            REPO_ROOT, "scripts", "data",
            f"reprice_drops_g{gid}_npc{npc_id}_{datetime.utcnow():%Y%m%dT%H%M%S}.json")
        os.makedirs(os.path.dirname(backup_path), exist_ok=True)
        with open(backup_path, "w") as fh:
            json.dump({"group_id": gid, "npc_id": npc_id, "prices": prices,
                       "drops": [{"drop_id": int(r.drop_id), "player_id": int(r.player_id),
                                  "item_id": int(r.item_id), "value": int(r.value),
                                  "date_added": str(r.date_added)} for r in changed]},
                      fh, indent=1)
        print(f"\nPrevious values saved to {backup_path}")
        for item_id in prices:
            ids = [int(r.drop_id) for r in changed if int(r.item_id) == item_id]
            if ids:
                db.execute(text("UPDATE drops SET value = :v WHERE drop_id IN :ids")
                           .bindparams(bindparam("ids", expanding=True)),
                           {"v": prices[item_id], "ids": ids})
        db.commit()
        print(f"Updated {len(changed)} drops.")

    touched = rows if args.rebuild_only else changed
    if not touched:
        print("Nothing to rebuild.")
        return 0
    touched_players = sorted({int(r.player_id) for r in touched})

    # 1. Hourly rollup cells.
    item_cells = {(int(r.player_id), int(r.item_id), r.date_added.strftime("%Y-%m-%d-%H"),
                   _partition_of(r.date_added)) for r in touched}
    npc_cells = {(pid, npc_id, hour, part) for pid, _item, hour, part in item_cells}
    for pid, item_id, hour, part in item_cells:
        db.execute(_REFOLD_ITEM_CELL_SQL, {"player_id": pid, "item_id": item_id,
                                           "date_hour": hour, "partition": part})
    for pid, npc, hour, part in npc_cells:
        db.execute(_REFOLD_NPC_CELL_SQL, {"player_id": pid, "npc_id": npc,
                                          "date_hour": hour, "partition": part})
    db.commit()
    print(f"Re-folded {len(item_cells)} item and {len(npc_cells)} npc rollup cells.")

    # 2. Player totals and player boards.
    rebuilt = 0
    for index, pid in enumerate(touched_players, 1):
        try:
            if force_update_player(pid, db):
                rebuilt += 1
        except Exception as exc:
            print(f"  ! force_update_player({pid}) failed: {exc}", flush=True)
            db.rollback()
        if index % 10 == 0 or index == len(touched_players):
            print(f"  ... {index}/{len(touched_players)} players", flush=True)
    print(f"Rebuilt Redis totals for {rebuilt}/{len(touched_players)} players.")

    # 3. Per-NPC boards, absolute.
    totals = db.execute(text(
        "SELECT player_id, YEAR(date_added)*100 + MONTH(date_added) AS part, SUM(value*quantity) "
        "FROM drops FORCE INDEX (ix_drops_npc_id) "
        "WHERE npc_id = :npc AND player_id IN :ids AND hidden != 1 GROUP BY player_id, part"
    ).bindparams(bindparam("ids", expanding=True)),
        {"npc": npc_id, "ids": touched_players}).fetchall()
    all_time = defaultdict(int)
    monthly = defaultdict(int)
    for pid, part, total in totals:
        all_time[int(pid)] += int(total)
        monthly[(int(pid), int(part))] = int(total)
    pipe = conn.pipeline(transaction=False)
    writes = 0
    ttl = RedisLootTracker._NPC_MONTH_TTL
    for pid in touched_players:
        scopes = ["leaderboard:npc:%d" % npc_id] + [
            f"leaderboard:group:{g}:npc:{npc_id}" for g in sorted(memberships[pid])]
        for base in scopes:
            pipe.zadd(base, {str(pid): all_time[pid]})
            writes += 1
            for (p, part), total in monthly.items():
                if p == pid:
                    pipe.zadd(f"{base}:{part}", {str(pid): total})
                    pipe.expire(f"{base}:{part}", ttl)
                    writes += 1
    pipe.execute()
    print(f"Set {writes} per-NPC board scores.")

    # 4. Closed-month group totals, where provably the plain member-sum.
    for (part, g), (published, before, exact) in sorted(gl_plan.items()):
        if part >= now_part or not exact:
            continue
        after = _member_sum(conn, part, g)
        if after != before:
            conn.zadd(f"gleaderboard:{part}", {g: after})
            print(f"gleaderboard:{part} group {g}: {before:,} -> {after:,}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
