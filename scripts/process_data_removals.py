"""Erase data-removal requests whose grace period is over, run undos, expire exports.

Run hourly by droptracker-data-removal.timer. First, every ``restore_requested``
request (an undo asked for within 7 days of the erase) is restored from its
export. Then, for each ``scheduled`` request past its ``purge_after`` (12 hours
after approval): write the private JSON export, anonymize the bot's Discord
posts about a player, erase the rows (``services/data_removal.py``). Last,
delete exports older than their 7-day retention, which makes those removals
final.

Dry-run by default; ``--apply`` to write. Runs as ``user``, which owns the
screenshot tree it deletes from and the export directory.

Run: cd /store/droptracker/disc && venv/bin/python -m scripts.process_data_removals [--apply]
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))

from db.models.base import Session  # noqa: E402
from services import data_removal as dr  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    s = Session()
    try:
        restores = dr.run_restores(s, apply=args.apply)
        for r in restores:
            print(json.dumps(r, default=str))
        results = dr.run_due(s, apply=args.apply, bot_token=os.getenv("BOT_TOKEN"))
        for r in results:
            print(json.dumps(r, default=str))
        expired = dr.expire_exports(s, apply=args.apply)
        print(f"restores: {len(restores)}; due requests: {len(results)}; "
              f"exports expired: {len(expired)}"
              + ("" if args.apply else " (dry run)"))
        return 1 if any("error" in r for r in restores + results) else 0
    finally:
        s.close()


if __name__ == "__main__":
    sys.exit(main())
