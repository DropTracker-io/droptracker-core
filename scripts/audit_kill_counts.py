"""Check every stored boss kill count against the official hiscores, and fix
the ones that are provably too high.

Dry-run by default; ``--apply`` writes. Idempotent.

    ./venv/bin/python -m scripts.audit_kill_counts            # report
    ./venv/bin/python -m scripts.audit_kill_counts --apply    # correct them
    ./venv/bin/python -m scripts.audit_kill_counts --drops --apply --backup FILE

What is checked
---------------
* ``player_npc_kc.kill_count`` (the plugin's running count for a boss) against
  the player's newest trusted hiscores reading. A count that has not moved for
  seven hours before the reading and is still above it is wrong: OSRS logs
  every account out after six, so the hiscores had caught up. It is set to the
  hiscores' figure; ``announced_kc`` keeps the old one so no milestone is
  announced twice (`utils.stat_snapshots.correct_plugin_boss_counts`). The
  hiscores poller does the same for each player as it reads them; this script
  does everyone at once and is the report.
* With ``--drops``: ``drops.kill_count`` on individual drops, for the same
  (player, boss) pairs. A kill count above the player's count today cannot
  have been right when the drop happened. Those are cleared (NULL, "unknown"),
  and with ``--backup`` each (drop_id, old value) is written out first.

What cannot be checked, and is left alone: bosses the hiscores do not rank the
player in, counters that are not the hiscores' counter (Colosseum chests and
the rest of ``PLUGIN_COUNT_DIFFERS``), players never read from the hiscores,
and counts that moved in the last seven hours.
"""
from __future__ import annotations

import argparse
import collections
import json
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--apply", action="store_true", help="write the corrections")
    parser.add_argument("--drops", action="store_true", help="also check drops.kill_count")
    parser.add_argument("--backup", help="with --drops --apply: write cleared (drop_id, kill_count) here first")
    parser.add_argument("--limit", type=int, default=0, help="stop after this many players (0 = all)")
    args = parser.parse_args()

    from sqlalchemy import text

    from db.models import PlayerStatSnapshot
    from db.models.base import Session
    from utils import stat_snapshots as store
    from utils.wiseoldman import wom_boss_metric

    session = Session()
    try:
        player_ids = [pid for (pid,) in session.execute(text(
            "SELECT DISTINCT player_id FROM player_npc_kc ORDER BY player_id")).fetchall()]
        if args.limit:
            player_ids = player_ids[:args.limit]
        totals = collections.Counter()
        by_boss = collections.Counter()
        by_gap = collections.Counter()
        changes = []          # (player_id, npc_id, npc_name, old, new)
        for index, player_id in enumerate(player_ids, 1):
            reading = (
                session.query(PlayerStatSnapshot)
                .filter(PlayerStatSnapshot.player_id == player_id,
                        PlayerStatSnapshot.source == store.SOURCE_HISCORES,
                        PlayerStatSnapshot.flagged.is_(False))
                .order_by(PlayerStatSnapshot.taken_at.desc())
                .first()
            )
            rows = session.execute(text(
                "SELECT k.npc_id, n.npc_name, k.kill_count, k.updated_at FROM player_npc_kc k "
                "JOIN npc_list n ON n.npc_id = k.npc_id WHERE k.player_id = :p"), {"p": player_id}).fetchall()
            if reading is None:
                totals["players never read from the hiscores"] += 1
                continue
            totals["players checked"] += 1
            truth = store.decode_activities(reading.activities)
            for npc_id, name, kill_count, updated_at in rows:
                metric = wom_boss_metric(name)
                if not metric:
                    continue
                if metric in store.PLUGIN_COUNT_DIFFERS or not store.counts_only_up(metric):
                    totals["counts for a different counter (not checked)"] += 1
                    continue
                if metric not in truth:
                    totals["counts for a boss the hiscores do not rank them in (not checked)"] += 1
                    continue
                totals["counts checked"] += 1
                if kill_count <= truth[metric]:
                    totals["counts at or below the hiscores"] += 1
                    continue
                settled = store.settled_boss_count(int(kill_count), updated_at, truth[metric], reading.taken_at)
                if settled >= kill_count:
                    totals["counts above the hiscores but moved in the last 7h (left)"] += 1
                    continue
                totals["counts too high"] += 1
                by_boss[name] += 1
                gap = kill_count - settled
                by_gap["1" if gap == 1 else "2" if gap == 2 else "3-9" if gap < 10 else "10+"] += 1
                changes.append((player_id, npc_id, name, int(kill_count), settled))
            if args.apply and any(c[0] == player_id for c in changes[-len(rows):]):
                store.correct_plugin_boss_counts(session, player_id, truth, reading.taken_at, wom_boss_metric)
                session.commit()
            if index % 2000 == 0:
                print(f"  ... {index} of {len(player_ids)} players", file=sys.stderr)

        print(("Corrected" if args.apply else "Would correct") + f" {len(changes)} stored kill counts "
              f"on {len({c[0] for c in changes})} players.")
        for key, count in sorted(totals.items()):
            print(f"  {count:>7}  {key}")
        if changes:
            print("  too high by:", dict(sorted(by_gap.items())))
            print("  bosses:", by_boss.most_common(10))
            print("  largest:", sorted(changes, key=lambda c: c[3] - c[4], reverse=True)[:8])

        if args.drops:
            cleared = []
            for player_id, npc_id, name, old, new in changes if not args.apply else _still_listed(changes):
                rows = session.execute(text(
                    "SELECT drop_id, kill_count FROM drops WHERE player_id = :p AND npc_id = :n "
                    "AND kill_count > :truth"), {"p": player_id, "n": npc_id, "truth": new}).fetchall()
                cleared.extend((int(d), int(k), player_id, name, new) for d, k in rows)
            print(("Cleared" if args.apply else "Would clear") + f" the kill count on {len(cleared)} drops "
                  f"(above the player's count today).")
            if args.apply and cleared:
                if args.backup:
                    with open(args.backup, "w") as fh:
                        json.dump([{"drop_id": d, "kill_count": k, "player_id": p, "npc": n, "hiscores": t}
                                   for d, k, p, n, t in cleared], fh)
                    print(f"  backup written to {args.backup}")
                ids = [d for d, *_ in cleared]
                for start in range(0, len(ids), 500):
                    chunk = ids[start:start + 500]
                    session.execute(text("UPDATE drops SET kill_count = NULL WHERE drop_id IN :ids")
                                    .bindparams(__import__("sqlalchemy").bindparam("ids", expanding=True)),
                                    {"ids": chunk})
                session.commit()
        if not args.apply and changes:
            print("\nDry run. Re-run with --apply to write.")
        return 0
    finally:
        session.close()


def _still_listed(changes):
    return changes


if __name__ == "__main__":
    raise SystemExit(main())
