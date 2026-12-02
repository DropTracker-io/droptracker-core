"""Delete user-level clan memberships the user no longer has (ticket #557).

``Player.add_group`` writes two ``user_group_association`` rows: the player's
own, and one for the player's user (``user_id`` set, ``player_id`` NULL). Until
the fix that shipped with this script, ``Player.remove_group`` only took the
player's row away, so everyone whose account ever left a clan kept the user
row. That row is what the site's "My groups" and Nitro boost credit read, so
they kept showing, and crediting, the clan the player had left.

A user row is stale when, for that group:
  * none of the user's players is in it, and
  * the user holds no ``group_admins`` grant there (a group's creator gets a
    user row with no player behind it, and stays its owner regardless).

The global group (id <= 2) is left alone.

Dry-run by default; ``--apply`` deletes and then asks the webhook bot to re-run
the Nitro reconcile, so boost credit moves off clans the booster left.

    python -m scripts.prune_stale_user_memberships              # dry run
    python -m scripts.prune_stale_user_memberships --user 4826  # one user
    python -m scripts.prune_stale_user_memberships --apply
"""
from __future__ import annotations

import argparse
from collections import Counter

from dotenv import load_dotenv

load_dotenv()

from sqlalchemy import text  # noqa: E402

from db.models import Session  # noqa: E402

GLOBAL_GROUP_MAX_ID = 2

STALE_SQL = """
    SELECT uga.id, uga.user_id, uga.group_id, g.group_name
    FROM user_group_association uga
    LEFT JOIN `groups` g ON g.group_id = uga.group_id
    WHERE uga.player_id IS NULL
      AND uga.user_id IS NOT NULL
      AND uga.group_id > :global_max
      {user_filter}
      AND NOT EXISTS (
          SELECT 1 FROM user_group_association p
          JOIN players pl ON pl.player_id = p.player_id
          WHERE pl.user_id = uga.user_id AND p.group_id = uga.group_id
      )
      AND NOT EXISTS (
          SELECT 1 FROM group_admins ga
          WHERE ga.user_id = uga.user_id AND ga.group_id = uga.group_id
      )
    ORDER BY uga.user_id, uga.group_id
"""


def find_stale(session, user_id: int | None = None) -> list[dict]:
    params = {"global_max": GLOBAL_GROUP_MAX_ID}
    user_filter = ""
    if user_id is not None:
        user_filter = "AND uga.user_id = :user_id"
        params["user_id"] = int(user_id)
    rows = session.execute(text(STALE_SQL.format(user_filter=user_filter)), params)
    return [dict(r._mapping) for r in rows]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true", help="delete the stale rows")
    ap.add_argument("--user", type=int, default=None, help="only this user_id")
    ap.add_argument("--show", type=int, default=25, help="rows to list (default 25)")
    args = ap.parse_args(argv)

    session = Session()
    try:
        stale = find_stale(session, args.user)
        users = {r["user_id"] for r in stale}
        print(f"Stale user-level memberships: {len(stale)} rows, {len(users)} users")
        by_group = Counter((r["group_id"], r["group_name"]) for r in stale)
        for (gid, name), n in by_group.most_common(10):
            print(f"  group {gid} {name!r}: {n}")
        for r in stale[: args.show]:
            print(f"  row {r['id']}: user {r['user_id']} -> group {r['group_id']} {r['group_name']!r}")
        if args.show and len(stale) > args.show:
            print(f"  ... {len(stale) - args.show} more")

        if not args.apply:
            print("Dry run; nothing changed. Re-run with --apply to delete.")
            return 0
        if not stale:
            return 0

        ids = [int(r["id"]) for r in stale]
        deleted = 0
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            # ids are ints read back from the table above, never user input.
            res = session.execute(text(
                "DELETE FROM user_group_association WHERE player_id IS NULL AND id IN ("
                + ",".join(str(x) for x in chunk) + ")"
            ))
            deleted += res.rowcount or 0
        session.commit()
        print(f"Deleted {deleted} rows.")

        from services import nitro_attribution as na

        if na.request_reconcile():
            print("Asked the webhook bot to re-run the Nitro reconcile.")
        else:
            print("Could not flag a Nitro reconcile; it will catch up on its next interval.")
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
