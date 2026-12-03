#!/usr/bin/env python3
"""
Re-price the clan points one group already paid for one source's drops.

Why this exists
---------------
Frontier PvM (group 190) pinned every Fractured Archive unique to a flat
8 points with a per-item point rule while the release prices were still
falling, then removed the rule once prices settled and asked (Sokira2,
2026-11-20) for the drops already obtained to be paid at today's prices.

What it does
------------
For every drop from ``--npc`` that already holds ``player_points`` rows in
``--group``, it works out what the drop is worth under the group's CURRENT
drop rule at today's GE price, and rewrites those rows in place:

* the pot is ``point_awards._threshold_div(price * qty, divisor) * award``;
* it is divided between the same people who were paid the first time (the
  receiver and the clan members who shared it) with the production
  ``_compute_split_shares`` and the group's sharing method;
* each share then meets the group's per-submission min/max, as it would live.

Rows are updated, never inserted or deleted, so ``date_added`` (and with it
any season window) is untouched, and nobody who was not paid the first time
is paid now: a drop the group's rules refused stays refused.

Left alone, and listed: drops whose stored rows do not look like one clean
award (a player paid twice, no receiver row), and any item that has no price.
The script refuses to run while a per-item/per-NPC point rule or a blacklist
entry still matches one of the items, because then "the current rule" is not
the value rule.

Usage
-----
    ./venv/bin/python -m scripts.reprice_drop_points --group 190 --npc 900006
    ./venv/bin/python -m scripts.reprice_drop_points --group 190 --npc 900006 --apply

    --price 34717=2338000000   pin an item's price instead of asking the GE
    --min-value 1000000        ignore drops whose item is priced below this
    --skip-decreases           leave drops whose rows would go DOWN
    --backup FILE              where --apply saves the rows as they were

Idempotent for a given set of prices: a second run changes nothing.
"""
import argparse
import asyncio
import json
import os
import sys
from collections import defaultdict
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(REPO_ROOT, ".env"))


def plan_drop(rows, receiver_id, pot, split_method, sharing, min_pts, max_pts):
    """New amount per ``player_points`` row for one drop.

    ``rows`` is ``[(row_id, player_id, amount)]``. Returns ``({row_id: new}, None)``
    or ``(None, reason)`` when the stored rows are not one clean award.
    """
    from data.submissions.point_awards import (
        _apply_submission_point_bounds,
        _compute_split_shares,
    )

    players = [r[1] for r in rows]
    if len(set(players)) != len(players):
        return None, "a player holds more than one row for this drop"
    receiver_rows = [r for r in rows if r[1] == receiver_id]
    if not receiver_rows:
        return None, "no row for the receiver"
    targets = [r for r in rows if r[1] != receiver_id]
    if targets and not sharing:
        return None, "shared rows exist but point sharing is off"
    per_target, receiver_share = _compute_split_shares(pot, len(targets), split_method)

    def bounded(v):
        return _apply_submission_point_bounds(v, min_submission_pts=min_pts,
                                              max_submission_pts=max_pts)

    new = {receiver_rows[0][0]: bounded(receiver_share)}
    for r in targets:
        new[r[0]] = bounded(per_target)
    return new, None


async def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--group", type=int, required=True)
    ap.add_argument("--npc", type=int, required=True)
    ap.add_argument("--price", action="append", default=[], metavar="ITEM_ID=GP")
    ap.add_argument("--min-value", type=int, default=1_000_000)
    ap.add_argument("--skip-decreases", action="store_true")
    ap.add_argument("--backup")
    ap.add_argument("--apply", action="store_true", help="write (default is a dry run)")
    args = ap.parse_args(argv)

    from sqlalchemy import text

    from data.submissions.point_awards import (
        _threshold_div,
        check_group_points_sharing,
        evaluate_point_list_rules,
        get_group_point_mods,
        get_group_submission_point_limits,
        get_point_config,
    )
    from db.models import session as db
    from utils import ge_value

    gid, npc_id = args.group, args.npc
    pinned = {int(k): int(v) for k, v in (p.split("=") for p in args.price)}

    rows = db.execute(text(
        "SELECT pp.id, pp.player_id, pp.amount, pp.reason, d.drop_id, d.player_id, "
        "       d.item_id, d.quantity, d.value, d.date_added, i.item_name, p.player_name "
        "FROM player_points pp "
        "JOIN drops d ON d.drop_id = pp.entry_id "
        "JOIN items i ON i.item_id = d.item_id "
        "JOIN players p ON p.player_id = d.player_id "
        "WHERE pp.group_id = :gid AND pp.reason LIKE 'drop%' AND d.npc_id = :npc "
        "  AND pp.date_added >= d.date_added - INTERVAL 1 DAY "
        "ORDER BY d.drop_id, pp.id"), {"gid": gid, "npc": npc_id}).fetchall()

    drops = defaultdict(list)
    meta = {}
    for (pp_id, pp_player, amount, _reason, drop_id, receiver, item_id, qty, value,
         when, item_name, receiver_name) in rows:
        drops[drop_id].append((pp_id, pp_player, int(amount)))
        meta[drop_id] = (receiver, item_id, int(qty or 1), int(value or 0), when,
                         item_name, receiver_name)

    # The group's rule as it stands today.
    config = await get_point_config(gid, db)
    parts = [p.strip() for p in str(config.get("drop") or "").split(",") if p.strip()]
    if not parts or int(parts[0]) <= 0:
        sys.exit(f"group {gid} has no drop award configured; nothing to re-price")
    award, divisor = int(parts[0]), (int(parts[1]) if len(parts) > 1 else 1) or 1
    sharing, split_method = await check_group_points_sharing(gid, db)
    min_pts, max_pts = await get_group_submission_point_limits(gid, db)
    db.rollback()  # the helpers above may have staged default config rows

    # Prices, and a hard stop if a special rule still covers one of the items.
    items = {m[1]: m[5] for m in meta.values()}
    mods = await get_group_point_mods(gid, db) or []
    prices = {}
    for item_id, name in sorted(items.items()):
        for mod in mods:
            if (mod.event_type or "any").lower() not in ("drop", "any"):
                continue
            if (mod.item_id or 0) in (0, item_id) and (mod.npc_id or 0) in (0, npc_id):
                sys.exit(f"point rule {mod.id} still overrides {name}; remove it first")
        allowed, _ = await evaluate_point_list_rules(gid, item_id=item_id, npc_id=npc_id,
                                                     external_session=db)
        if not allowed:
            sys.exit(f"{name} is blacklisted (or outside the whitelist) in group {gid}")
        prices[item_id] = pinned.get(item_id) or int(await ge_value._price_by_id(item_id) or 0)

    print(f"{'APPLY' if args.apply else 'DRY RUN'}: group {gid}, npc {npc_id}")
    print(f"rule: {award} pt per {divisor:,} gp | sharing={sharing} ({split_method}) | "
          f"per-player min {min_pts} / max {max_pts}\n")
    print("prices used:")
    for item_id, name in sorted(items.items(), key=lambda kv: -prices[kv[0]]):
        note = "" if prices[item_id] >= args.min_value else "   (below --min-value, ignored)"
        print(f"  {name:<28} {prices[item_id]:>14,} gp{note}")
    print()

    names = dict(db.execute(text(
        "SELECT player_id, player_name FROM players WHERE player_id IN :ids"
    ).bindparams(__import__("sqlalchemy").bindparam("ids", expanding=True)),
        {"ids": sorted({r[1] for r in rows})}).fetchall()) if rows else {}

    changes, backup, skipped = [], [], []
    per_player = defaultdict(int)
    before_total = after_total = 0
    for drop_id in sorted(drops):
        receiver, item_id, qty, value, when, item_name, receiver_name = meta[drop_id]
        price = prices[item_id]
        if price < args.min_value:
            continue
        pot = _threshold_div(price * qty, divisor) * award
        new, problem = plan_drop(drops[drop_id], receiver, pot, split_method, sharing,
                                 min_pts, max_pts)
        label = f"drop {drop_id} {when} {receiver_name}: {item_name} x{qty}"
        if problem:
            skipped.append(f"{label}: {problem}")
            continue
        old_sum = sum(r[2] for r in drops[drop_id])
        new_sum = sum(new.values())
        if args.skip_decreases and new_sum < old_sum:
            skipped.append(f"{label}: would go down {old_sum} -> {new_sum} (--skip-decreases)")
            continue
        before_total += old_sum
        after_total += new_sum
        detail = []
        for pp_id, player_id, amount in drops[drop_id]:
            detail.append(f"{names.get(player_id, player_id)} {amount}->{new[pp_id]}")
            if new[pp_id] != amount:
                changes.append((pp_id, new[pp_id]))
                backup.append({"id": pp_id, "player_id": player_id, "amount": amount,
                               "new_amount": new[pp_id], "drop_id": drop_id})
                per_player[player_id] += new[pp_id] - amount
        mark = "  " if new_sum >= old_sum else "v "
        print(f"{mark}{label} (was {value:,} gp) pot {pot}: {old_sum} -> {new_sum} | "
              + ", ".join(detail))

    print(f"\n{len(drops)} drops hold points; {len(changes)} rows change; "
          f"total {before_total} -> {after_total} ({after_total - before_total:+d})")
    print("\nnet change per player:")
    for player_id, delta in sorted(per_player.items(), key=lambda kv: -kv[1]):
        print(f"  {str(names.get(player_id, player_id)):<16} {delta:+d}")
    if skipped:
        print("\nleft alone:")
        for line in skipped:
            print(f"  {line}")

    if not args.apply:
        db.rollback()
        print("\nRe-run with --apply to write.")
        return

    backup_path = args.backup or os.path.join(
        REPO_ROOT, "scripts", "data",
        f"reprice_points_g{gid}_npc{npc_id}_{datetime.utcnow():%Y%m%dT%H%M%S}.json")
    os.makedirs(os.path.dirname(backup_path), exist_ok=True)
    with open(backup_path, "w") as fh:
        json.dump({"group_id": gid, "npc_id": npc_id, "prices": prices, "rows": backup}, fh, indent=1)
    for pp_id, amount in changes:
        db.execute(text("UPDATE player_points SET amount = :a, date_updated = NOW() "
                        "WHERE id = :id AND group_id = :gid"),
                   {"a": amount, "id": pp_id, "gid": gid})
    db.commit()
    print(f"\nWrote {len(changes)} rows. Previous amounts saved to {backup_path}")


if __name__ == "__main__":
    asyncio.run(main())
