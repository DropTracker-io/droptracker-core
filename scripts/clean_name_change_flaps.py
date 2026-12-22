#!/usr/bin/env python3
"""Remove the back-and-forth rows the old roster sync wrote into
``player_name_changes``.

    venv/bin/python -m scripts.clean_name_change_flaps            # dry run
    venv/bin/python -m scripts.clean_name_change_flaps --player 5774196
    venv/bin/python -m scripts.clean_name_change_flaps --apply

Until the sync learned to leave a plugin-proven name alone
(utils/name_changes.py), WOM's stale name was copied back over ours and the
next submission renamed the row again, up to 62 times for one account. The
profile's "Formerly" list already folds those rows; this makes the table
itself, the WOM-shaped ``/names`` endpoints and Wrapped read true.

Dry run by default. Idempotent: a second run finds nothing.
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="write the changes")
    parser.add_argument("--player", type=int, help="only this player_id")
    parser.add_argument("--show", type=int, default=10, help="players to print in detail")
    args = parser.parse_args()

    from sqlalchemy import text

    from db.models.base import Session
    from utils.name_changes import flap_repairs

    s = Session()
    try:
        where = "WHERE player_id = :p" if args.player else ""
        rows = s.execute(
            text(f"SELECT player_id, id, old_name, new_name FROM player_name_changes {where} "
                 "ORDER BY player_id, created_at, id"),
            {"p": args.player} if args.player else {},
        ).fetchall()
        by_player: dict = {}
        for player_id, row_id, old_name, new_name in rows:
            by_player.setdefault(int(player_id), []).append((int(row_id), old_name, new_name))

        total_delete = total_rewrite = touched = 0
        for player_id, history in by_player.items():
            delete, rewrite = flap_repairs(history)
            if not delete and not rewrite:
                continue
            touched += 1
            total_delete += len(delete)
            total_rewrite += len(rewrite)
            if touched <= args.show:
                gone = set(delete)
                after = [(rewrite.get(i, o), n) for i, o, n in history if i not in gone]
                print(f"player {player_id}: {len(history)} rows -> {len(after)}: "
                      + ", ".join(f"{o} > {n}" for o, n in after))
            if args.apply:
                for start in range(0, len(delete), 500):
                    chunk = delete[start:start + 500]
                    s.execute(text("DELETE FROM player_name_changes WHERE id IN :ids")
                              .bindparams(__import__("sqlalchemy").bindparam("ids", expanding=True)),
                              {"ids": chunk})
                for row_id, old_name in rewrite.items():
                    s.execute(text("UPDATE player_name_changes SET old_name = :o WHERE id = :i"),
                              {"o": str(old_name)[:20], "i": row_id})
        if args.apply:
            s.commit()
        print(f"{'APPLIED' if args.apply else 'dry run'}: {len(rows)} rows, {len(by_player)} players; "
              f"{touched} players touched, {total_delete} rows deleted, {total_rewrite} re-pointed")
        return 0
    finally:
        s.rollback()
        s.close()


if __name__ == "__main__":
    raise SystemExit(main())
