"""Generate year-end Wrapped stories (ops + batch entry point).

Three phases, run in order (``--phase all`` does all three):

1. ``compute``: build each player's story and store it (scope ``wrapped``).
   Closed months that have no monthly card yet get one along the way, exactly
   as opening the recap page would.
2. ``calibrate``: read every stored story's raw luck lines, drop the lines the
   whole population never receives, and store the luck quantiles (scope
   ``wrapped_meta``, subject 0).
3. ``rescore``: re-run luck, persona and slide choice on every stored story
   with that calibration, so every percentile is "among DropTracker players".

Dry run by default; ``--apply`` writes. Runs at low CPU priority and sleeps
between players (``--sleep``): the prod box is CPU-bound, and the per-player
reads are 0.5-3 s each. Never issue a year-wide query across all players here;
one measured on 2026-12-16 ran past the client timeout.

Usage
-----
    # one player, printed (writes nothing)
    python -m scripts.generate_wrapped --player 6959 --show

    # the top 500 players by 2026 loot, stored
    python -m scripts.generate_wrapped --limit 500 --apply

    # everyone with 10M+ in the year, then calibrate and rescore
    python -m scripts.generate_wrapped --min-loot 10000000 --phase all --apply

    # only accounts claimed by a site user
    python -m scripts.generate_wrapped --claimed-only --apply

    # clan stories (services/wrapped_group): one clan shown, or all then ranked
    python -m scripts.generate_wrapped --phase groups --group 7 --show
    python -m scripts.generate_wrapped --phase groups --apply
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import bindparam, text  # noqa: E402

from db import Session  # noqa: E402
from services import wrapped  # noqa: E402
from services import wrapped_group  # noqa: E402


def default_through(year: int, today: date | None = None) -> date | None:
    """A finished year needs no cut. An open one is cut at yesterday, the last
    day whose drops have all landed."""
    today = today or date.today()
    if today.year > year:
        return None
    return today - timedelta(days=1)


def candidates(year: int, through: date | None, min_loot: int, limit: int | None,
               claimed_only: bool, players: list[int]) -> list[int]:
    if players:
        return players
    from web_api.common import _rc

    through_month = 12 if through is None else through.month
    # annual_rank builds (and caches) the union board as a side effect.
    wrapped.annual_rank(-1, year, through_month)
    conn = _rc()
    key = wrapped.annual_board_key(year, through_month)
    ids = [int(x) for x in conn.zrevrangebyscore(key, "+inf", max(min_loot, 1))]
    if claimed_only and ids:
        s = Session()
        try:
            claimed = set()
            for i in range(0, len(ids), 2000):
                chunk = ids[i:i + 2000]
                rows = s.execute(
                    text("SELECT player_id FROM players WHERE player_id IN :ids "
                         "AND user_id IS NOT NULL")
                    .bindparams(bindparam("ids", expanding=True)),
                    {"ids": chunk},
                ).fetchall()
                claimed.update(int(r[0]) for r in rows)
            ids = [i for i in ids if i in claimed]
        finally:
            s.rollback()
            s.close()
    return ids[:limit] if limit else ids


def phase_compute(args, through) -> None:
    ids = candidates(args.year, through, args.min_loot, args.limit,
                     args.claimed_only, args.player)
    print(f"compute: {len(ids)} players, year {args.year}, through {through or 'year end'}")
    s = Session()
    calibration = wrapped.load_calibration(s, args.year)
    made = skipped = empty = failed = 0
    started = time.time()
    try:
        for n, pid in enumerate(ids, 1):
            if args.skip_existing and wrapped.load_wrapped(s, pid, args.year):
                skipped += 1
                continue
            t0 = time.time()
            try:
                payload = wrapped.compute_player_wrapped(
                    s, pid, args.year, through=through,
                    persist_months=args.apply, calibration=calibration,
                )
            except Exception as exc:  # one bad player must not end the run
                s.rollback()
                failed += 1
                print(f"  {pid}: FAILED {exc!r}")
                continue
            if payload is None:
                empty += 1
            else:
                made += 1
                if args.show:
                    shown = {k: v for k, v in payload.items() if k != "luck_lines"}
                    print(json.dumps(shown, indent=2, default=str))
                if args.apply:
                    wrapped.save_wrapped(s, pid, args.year, payload)
                    s.commit()
            if n % 25 == 0 or args.player:
                rate = n / max(time.time() - started, 1e-6)
                print(f"  {n}/{len(ids)} last={pid} {time.time() - t0:.1f}s "
                      f"made={made} empty={empty} failed={failed} ({rate:.2f}/s)")
            if args.sleep:
                time.sleep(args.sleep)
    finally:
        s.rollback()
        s.close()
    print(f"compute done: made={made} skipped={skipped} empty={empty} failed={failed} "
          f"in {time.time() - started:.0f}s{'' if args.apply else ' (dry run, nothing stored)'}")


def _stored_rows(s, year: int):
    return s.execute(
        text("SELECT subject_id, payload FROM recap_snapshots "
             "WHERE scope = :scope AND period = :period"),
        {"scope": wrapped.SCOPE_WRAPPED, "period": str(year)},
    ).fetchall()


def phase_calibrate(args) -> dict | None:
    s = Session()
    try:
        rows = _stored_rows(s, args.year)
        all_lines = []
        for _pid, blob in rows:
            try:
                all_lines.append(json.loads(blob).get("luck_lines") or [])
            except (TypeError, ValueError):
                continue
        cal = wrapped.build_calibration(all_lines)
        cal["built_at"] = datetime.now().isoformat(timespec="seconds")
        print(f"calibrate: {len(rows)} stories, {cal['players']} rated, "
              f"{len(cal['excluded'])} lines excluded, "
              f"quantiles={'yes' if cal.get('z_quantiles') else 'no (too few players)'}")
        for key in cal["excluded"][:40]:
            exp, rec = cal["pairs"][key]
            print(f"  excluded {key}: expected {exp:.1f}, received {rec}")
        if args.apply:
            wrapped.save_calibration(s, args.year, cal)
            s.commit()
        return cal
    finally:
        s.rollback()
        s.close()


def phase_rescore(args, calibration: dict | None) -> None:
    s = Session()
    try:
        if calibration is None:
            calibration = wrapped.load_calibration(s, args.year)
        if not calibration:
            print("rescore: no calibration stored; run --phase calibrate --apply first")
            return
        rows = _stored_rows(s, args.year)
        done = 0
        for pid, blob in rows:
            try:
                payload = json.loads(blob)
            except (TypeError, ValueError):
                continue
            wrapped.rescore(payload, calibration)
            done += 1
            if args.apply:
                wrapped.save_wrapped(s, int(pid), args.year, payload)
                if done % 200 == 0:
                    s.commit()
        if args.apply:
            s.commit()
        print(f"rescore: {done} stories{'' if args.apply else ' (dry run)'}")
    finally:
        s.rollback()
        s.close()


def phase_groups(args, through) -> None:
    """Every clan with a monthly card this year, then the annual clan rank
    across every stored clan story. The rare-drop scan runs once and is
    shared by all of them."""
    from services.recap import RosterTooLarge

    s = Session()
    made = empty = failed = 0
    started = time.time()
    try:
        ids = args.group or wrapped_group.groups_with_months(s, args.year)
        print(f"groups: {len(ids)} clans, year {args.year}, through {through or 'year end'}")
        for n, gid in enumerate(ids, 1):
            if args.skip_existing and wrapped_group.load_group_wrapped(s, gid, args.year):
                continue
            t0 = time.time()
            try:
                payload = wrapped_group.compute_group_wrapped(
                    s, gid, args.year, through=through, persist_months=args.apply)
            except RosterTooLarge:
                s.rollback()
                empty += 1
                continue
            except Exception as exc:  # one bad clan must not end the run
                s.rollback()
                failed += 1
                print(f"  group {gid}: FAILED {exc!r}")
                continue
            if payload is None:
                empty += 1
            else:
                made += 1
                missing = payload["facts"]["loot"].get("months_missing")
                if missing:
                    print(f"  group {gid}: made without {', '.join(missing)} (month compute failed)")
                if args.show:
                    print(json.dumps(payload, indent=2, default=str))
                if args.apply:
                    wrapped_group.save_group_wrapped(s, gid, args.year, payload)
                    s.commit()
            if n % 10 == 0 or args.group:
                print(f"  {n}/{len(ids)} last={gid} {time.time() - t0:.1f}s "
                      f"made={made} empty={empty} failed={failed}")
            if args.sleep:
                time.sleep(args.sleep)
        print(f"groups done: made={made} empty={empty} failed={failed} "
              f"in {time.time() - started:.0f}s{'' if args.apply else ' (dry run, nothing stored)'}")
        if not args.apply:
            return
        # Rank against every stored clan story, not only this run's.
        stored = {}
        for gid, blob in s.execute(
                text("SELECT subject_id, payload FROM recap_snapshots "
                     "WHERE scope = :scope AND period = :period AND subject_id <> 2"),
                {"scope": wrapped_group.SCOPE_GROUP_WRAPPED, "period": str(args.year)}).fetchall():
            # Group 2's story is the global one (scripts/generate_wrapped_global.py),
            # not a clan: it is never ranked or given a persona.
            try:
                stored[int(gid)] = json.loads(blob)
            except (TypeError, ValueError):
                continue
        wrapped_group.apply_ranks(stored)
        for gid, payload in stored.items():
            wrapped_group.save_group_wrapped(s, gid, args.year, payload)
        s.commit()
        print(f"groups ranked: {len(stored)} stories")
    finally:
        s.rollback()
        s.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--year", type=int, default=date.today().year)
    ap.add_argument("--through", type=date.fromisoformat, default=None,
                    help="last day to include (default: yesterday for an open year)")
    ap.add_argument("--phase", choices=("compute", "calibrate", "rescore", "all", "groups"), default="compute")
    ap.add_argument("--player", type=int, action="append", default=[])
    ap.add_argument("--group", type=int, action="append", default=[])
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--min-loot", type=int, default=1)
    ap.add_argument("--claimed-only", action="store_true")
    ap.add_argument("--skip-existing", action="store_true")
    ap.add_argument("--sleep", type=float, default=0.2, help="pause between players (s)")
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    try:
        os.nice(10)
    except OSError:
        pass
    through = args.through or default_through(args.year)

    if args.phase == "groups":
        phase_groups(args, through)
        return 0
    calibration = None
    if args.phase in ("compute", "all"):
        phase_compute(args, through)
    if args.phase in ("calibrate", "all"):
        calibration = phase_calibrate(args)
    if args.phase in ("rescore", "all"):
        phase_rescore(args, calibration)
    if args.phase == "all" and not args.apply:
        print("note: a dry run stores nothing, so calibrate/rescore only see earlier --apply runs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
