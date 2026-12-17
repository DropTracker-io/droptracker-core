"""Queue Wrapped GIFs/videos for the accounts that get one automatically.

Paid groups get media for every claimed account (an RSN a site user has
claimed) among their members; everyone else asks for theirs on the site. Only
accounts that already have a stored story are queued, so run
``scripts/generate_wrapped.py --claimed-only --apply`` first. Jobs go on the
low-priority (batch) queue, behind anything a person asked for.

Dry run by default; ``--apply`` queues. Already queued, rendering or done jobs
are left alone (``--force`` re-renders done/failed ones).

    python -m scripts.queue_wrapped_media                    # who would get one
    python -m scripts.queue_wrapped_media --kinds video --apply
    python -m scripts.queue_wrapped_media --player 6959 --kinds gif,video --apply
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import bindparam, text  # noqa: E402

from db import Session  # noqa: E402


def paid_group_ids(s) -> dict:
    """{group_id: tier key} for every group whose live pool covers a paid tier."""
    from db.entitlements import _ACTIVE_STATUSES, effective_group_tiers
    from db.models.subscriptions import GroupSubscription

    ids = [int(r[0]) for r in s.query(GroupSubscription.group_id)
           .filter(GroupSubscription.status.in_(tuple(_ACTIVE_STATUSES))).distinct()]
    return {gid: tier.key for gid, (tier, _total) in effective_group_tiers(s, ids).items()}


def claimed_members(s, group_ids) -> list[int]:
    if not group_ids:
        return []
    rows = s.execute(
        text("SELECT DISTINCT p.player_id FROM user_group_association uga "
             "JOIN players p ON p.player_id = uga.player_id "
             "WHERE uga.group_id IN :gids AND p.user_id IS NOT NULL")
        .bindparams(bindparam("gids", expanding=True)),
        {"gids": list(group_ids)},
    ).fetchall()
    return sorted(int(r[0]) for r in rows)


def with_story(s, year: int, player_ids: list[int]) -> set[int]:
    have = set()
    for i in range(0, len(player_ids), 2000):
        chunk = player_ids[i:i + 2000]
        rows = s.execute(
            text("SELECT subject_id FROM recap_snapshots WHERE scope = 'wrapped' "
                 "AND period = :period AND subject_id IN :ids")
            .bindparams(bindparam("ids", expanding=True)),
            {"period": str(year), "ids": chunk},
        ).fetchall()
        have.update(int(r[0]) for r in rows)
    return have


def main(argv=None) -> int:
    from services import wrapped_media as wm

    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--year", type=int, default=date.today().year)
    ap.add_argument("--kinds", default="gif,video")
    ap.add_argument("--player", type=int, action="append", default=[],
                    help="queue these accounts instead of the paid-group members")
    ap.add_argument("--group", type=int, action="append", default=[],
                    help="queue these clans' stories (instead of any players)")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    kinds = [k for k in args.kinds.split(",") if k in wm.KINDS]

    s = Session()
    try:
        if args.group:
            from services.wrapped_group import load_group_wrapped
            ready = {f"g{g}" for g in sorted(set(args.group))
                     if load_group_wrapped(s, g, args.year) is not None}
            print(f"{len(ready)} of {len(set(args.group))} clans have a stored {args.year} story")
        elif args.player:
            players = sorted(set(args.player))
            print(f"{len(players)} accounts given")
        else:
            groups = paid_group_ids(s)
            players = claimed_members(s, groups)
            print(f"{len(groups)} paid groups, {len(players)} claimed member accounts")
        if not args.group:
            ready = with_story(s, args.year, players)
            missing = [p for p in players if p not in ready]
            print(f"{len(ready)} have a stored {args.year} story; {len(missing)} do not "
                  f"(generate those first)")
    finally:
        s.rollback()
        s.close()

    if not args.apply:
        print(f"dry run: would queue {len(ready) * len(kinds)} jobs ({', '.join(kinds)})")
        return 0

    from web_api.common import _rc

    conn = _rc()
    tally: dict[str, int] = {}
    for pid in sorted(ready, key=str):
        for kind in kinds:
            out = wm.enqueue(conn, args.year, pid, kind, priority="lo", force=args.force)
            tally[out] = tally.get(out, 0) + 1
    print(f"queued: {tally}")
    print(f"queues now: {wm.queue_depths(conn)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
