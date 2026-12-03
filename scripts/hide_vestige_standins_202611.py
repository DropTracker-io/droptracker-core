"""Hide the seven manual "vestige" drops filed as stand-ins for Gold rings (bug #262).

On 2026-11-22 the Frontier PvM bingo (event 175) credited a DT2 vestige task
only once per player per vestige (fixed later that day, 6ad3833), so Gold
ring rolls stopped counting. Team members filed manual "vestige" drops in
their place. The proof says so: Vendusz's "Ultor vestige" screenshot shows
"received a drop: 2 x Gold ring (Vardorvis)", and 73Ted's shows the DM "Take
a random ss and submit it as a vestige pls". The manual rows are real drops
in the loot pipeline, so each player's GP picked up the vestige's full value
(about 517M across the seven), which is what the report calls "Gold ring
rolls add the full vestige value to a person's loot".

What --apply does, per drop (the admin hide path in
services/entry_modifier.py::_handle_hide_toggle, plus the parts it leaves
stale, see the drop-value-edit checklist):

1. ``drops.hidden = 1``, delete its ``player_points`` rows, mark its
   ``notified`` rows ``hidden``.
2. Take the value back out of ``player_item_hourly_totals`` /
   ``player_npc_hourly_totals`` (they fold at intake and ignore ``hidden``).
3. Take it back out of the per-NPC boards (``leaderboard:npc:*`` and
   ``leaderboard:group:{gid}:npc:*``, month and all-time): ZINCRBY-only keys a
   rebuild never touches. Only where the player's score covers the amount.
4. ``force_update_player`` for each player: monthly/all-time/day/week boards
   and per-group boards are rebuilt from non-hidden drops.

The Discord posts keep their text (the hide path's embed swap needs the bot);
event credits were already rejected or never used these rows.

Dry-run by default; ``--apply`` writes. Idempotent: hidden drops are skipped.
A JSON backup of every touched row is written before any change.

    ./venv/bin/python -m scripts.hide_vestige_standins_202611
    ./venv/bin/python -m scripts.hide_vestige_standins_202611 --apply
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text  # noqa: E402

from db import Session  # noqa: E402

DROP_IDS = (
    273828863, 273831170, 273841820,   # Vendusz: Ultor vestige x3 (Gold rings 273776235, 273820016)
    273862041, 273863946,              # Marcu s: Bellator + Magus vestige
    273868273,                         # Auri o: Ultor vestige
    273868698,                         # 73Ted: Ultor vestige
)


def _fmt(n) -> str:
    return f"{int(n):,}"


def _rows(session, sql, **params):
    result = session.execute(text(sql), params)
    cols = list(result.keys())
    return [dict(zip(cols, r)) for r in result.fetchall()]


def _backup(session, path):
    ids = ",".join(str(d) for d in DROP_IDS)
    payload = {"taken_at": datetime.now().isoformat(), "drop_ids": list(DROP_IDS)}
    for label, sql in (
        ("drops", f"SELECT * FROM drops WHERE drop_id IN ({ids})"),
        ("player_points", f"SELECT * FROM player_points WHERE entry_id IN ({ids})"),
        ("notified", f"SELECT * FROM notified WHERE drop_id IN ({ids})"),
    ):
        payload[label] = _rows(session, sql)
    with open(path, "w") as fh:
        json.dump(payload, fh, indent=2, default=str)
    print(f"  backup written -> {path}")


def _hour(dt) -> str:
    return dt.strftime("%Y-%m-%d-%H")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    args = ap.parse_args()

    from data.submissions.common import get_player_groups_with_global
    from db import Player
    from utils.redis import redis_client

    r = redis_client.client
    session = Session()
    ids = ",".join(str(d) for d in DROP_IDS)
    drops = _rows(session, f"""
        SELECT d.drop_id, d.player_id, p.player_name, d.item_id, i.item_name, d.npc_id,
               d.value, d.quantity, d.partition, d.date_added, d.hidden, d.source
        FROM drops d JOIN players p ON p.player_id = d.player_id
        JOIN items i ON i.item_id = d.item_id
        WHERE d.drop_id IN ({ids}) ORDER BY d.drop_id""")
    print(f"=== Hide vestige stand-ins (bug #262) — {'APPLY' if args.apply else 'DRY RUN'} ===\n")

    todo, total = [], 0
    for d in drops:
        gp = int(d["value"]) * int(d["quantity"])
        label = f"drop {d['drop_id']} {d['player_name']} {d['item_name']} {_fmt(gp)} ({d['source']})"
        if d["source"] != "manual":
            print(f"  {label}: not a manual submission — refusing")
            continue
        if d["hidden"]:
            print(f"  {label}: already hidden — skip")
            continue
        player = session.query(Player).filter(Player.player_id == d["player_id"]).first()
        gids = [g.group_id for g in get_player_groups_with_global(session, player)]
        hour = _hour(d["date_added"])
        item_row = _rows(session, "SELECT id, total_value, drop_count FROM player_item_hourly_totals "
                                  "WHERE player_id=:p AND item_id=:i AND date_hour=:h",
                         p=d["player_id"], i=d["item_id"], h=hour)
        npc_row = _rows(session, "SELECT id, total_value, drop_count FROM player_npc_hourly_totals "
                                 "WHERE player_id=:p AND npc_id=:n AND date_hour=:h",
                        p=d["player_id"], n=d["npc_id"], h=hour)
        pts = _rows(session, "SELECT id, group_id, amount FROM player_points WHERE entry_id=:e",
                    e=d["drop_id"])
        npc_keys = []
        for gid in [None] + gids:
            base = (f"leaderboard:npc:{d['npc_id']}" if gid is None
                    else f"leaderboard:group:{gid}:npc:{d['npc_id']}")
            for key in (f"{base}:{d['partition']}", base):
                score = r.zscore(key, d["player_id"])
                if score is not None and score >= gp:
                    npc_keys.append((key, score))
        print(f"  {label}")
        print(f"     hidden 0 -> 1; player_points delete {[(p['group_id'], p['amount']) for p in pts]}")
        for name, row in (("item_hourly", item_row), ("npc_hourly", npc_row)):
            if row:
                row = row[0]
                print(f"     {name} id={row['id']} {_fmt(row['total_value'])} -> "
                      f"{_fmt(int(row['total_value']) - gp)}")
            else:
                print(f"     {name}: no row for {hour}")
        print(f"     npc boards: {len(npc_keys)} key(s) -{_fmt(gp)}")
        todo.append((d, gp, item_row, npc_row, npc_keys))
        total += gp

    print(f"\n  {len(todo)} drop(s), {_fmt(total)} gp out of loot totals")
    if not todo:
        print("Nothing to do.")
        return 0
    if not args.apply:
        print("\n(dry run — nothing written. Re-run with --apply.)")
        return 0

    backup = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          f"hide_vestige_standins_202611_backup_{datetime.now():%Y%m%dT%H%M%S}.json")
    _backup(session, backup)
    for d, gp, item_row, npc_row, _keys in todo:
        session.execute(text("UPDATE drops SET hidden=1 WHERE drop_id=:d"), {"d": d["drop_id"]})
        session.execute(text("DELETE FROM player_points WHERE entry_id=:d"), {"d": d["drop_id"]})
        session.execute(text("UPDATE notified SET status='hidden' WHERE drop_id=:d"),
                        {"d": d["drop_id"]})
        if item_row:
            session.execute(text(
                "UPDATE player_item_hourly_totals SET total_value=total_value-:v, "
                "drop_count=GREATEST(drop_count-1,0), quantity=GREATEST(quantity-:q,0) WHERE id=:i"),
                {"v": gp, "q": int(d["quantity"]), "i": item_row[0]["id"]})
        if npc_row:
            session.execute(text(
                "UPDATE player_npc_hourly_totals SET total_value=total_value-:v, "
                "drop_count=GREATEST(drop_count-1,0) WHERE id=:i"),
                {"v": gp, "i": npc_row[0]["id"]})
    session.commit()
    print("  DB committed.")

    for d, gp, _i, _n, npc_keys in todo:
        for key, _score in npc_keys:
            r.zincrby(key, -gp, d["player_id"])
    from services.redis_updates import loot_tracker

    for pid in sorted({d["player_id"] for d, *_ in todo}):
        ok = loot_tracker.force_update_player(pid, session_to_use=session)
        print(f"  redis rebuild player {pid}: {'ok' if ok else 'FAILED'}")
    print(f"\nDone. Backup: {backup}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
