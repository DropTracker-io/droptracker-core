"""Make "DropTracker Wrapped - Global": the whole site's year (services/wrapped_global.py).

Dry run by default: prints what the story would say. ``--apply`` stores it as
group 2's story with the Scape Santa soundtrack. It renders like any clan
story, and nobody is sent anything:

    python -m scripts.generate_wrapped_global                 # look first
    python -m scripts.generate_wrapped_global --apply
    python -m scripts.queue_wrapped_media --group 2 --kinds video --apply
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import Session  # noqa: E402


def _summary(payload: dict) -> str:
    f = payload["facts"]
    lines = [
        f"players with loot: {f['clan']['members_active']:,}",
        f"loot: {f['loot']['total']:,} GP, drops {f['loot']['drops']:,}, peak {f['loot']['peak_month']}",
        "top players: " + ", ".join(f"{m['name']} {m['loot'] / 1e9:.1f}B" for m in f["members"][:5]),
        "biggest drops: " + ", ".join(f"{d.get('item')} ({d.get('player')}, {d['value'] / 1e6:,.0f}M)"
                                      for d in f["loot"]["biggest_drops"][:5]),
        "moments: " + ", ".join(f"{m.get('item')} ({m.get('player')})" for m in f["moments"][:5]),
        "top bosses: " + ", ".join(f"{n['name']} {n['loot'] / 1e9:.0f}B" for n in f["loot"]["top_npcs"]),
        f"pets: {(f['pets'] or {}).get('total')} of {(f['pets'] or {}).get('kinds')} kinds",
        f"deaths: {(f['deaths'] or {}).get('total')}, planker {(f['deaths'] or {}).get('planker')}",
        f"skills: {(f['skills'] or {}).get('xp')} XP over {(f['skills'] or {}).get('measured')} measured players",
        f"achievements: {f['achievements']}",
        "awards: " + ", ".join(f"{a['label']}: {a['name']} {a['value']:,}" for a in f["awards"]),
        f"habits: {f['habits'].get('prime_hour')}:00 UTC, {f['habits'].get('top_weekday')}",
        "slides: " + ", ".join(s["kind"] for s in payload["slides"]),
    ]
    return "\n".join("  " + line for line in lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--year", type=int, default=date.today().year)
    ap.add_argument("--show", action="store_true", help="print the whole payload")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    from scripts.generate_wrapped import default_through
    from services import wrapped_design, wrapped_global as wgl
    from services.wrapped_group import save_group_wrapped

    through = default_through(args.year)
    s = Session()
    try:
        t0 = time.time()
        payload = wgl.compute_global_wrapped(s, args.year, through=through)
        if payload is None:
            print("no loot recorded for that year")
            return 1
        print(f"global {args.year} through {through or 'year end'} in {time.time() - t0:.0f}s")
        print(_summary(payload))
        if args.show:
            print(json.dumps(payload, indent=2, default=str))
        if not args.apply:
            print("dry run: nothing stored")
            return 0
        save_group_wrapped(s, wgl.GLOBAL_GROUP_ID, args.year, payload)
        design = wrapped_design.load(s, wgl.GLOBAL_GROUP_ID, args.year) or {}
        if design.get("music") != wgl.GLOBAL_TRACK:
            wrapped_design.save(s, wgl.GLOBAL_GROUP_ID, args.year,
                                {**design, "music": wgl.GLOBAL_TRACK}, None)
        s.commit()
        print(f"stored as group {wgl.GLOBAL_GROUP_ID}'s {args.year} story, music {wgl.GLOBAL_TRACK}")
        return 0
    finally:
        s.rollback()
        s.close()


if __name__ == "__main__":
    raise SystemExit(main())
