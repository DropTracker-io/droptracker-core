"""Fill the bot's uptime history in from the systemd journal, for the days
before services/bot_presence.py began recording (2026-12-30).

A minute is up unless it lies wholly inside an outage: from the journal's
"Stopping"/crash line for droptracker-core to the bot's next "Connected as", or
a minute the bot logged "Bot is not ready". Starts at the first full minute
after the journal's oldest line. Only adds minutes, so it is safe to re-run.

    venv/bin/python -m scripts.backfill_bot_uptime            # dry run
    venv/bin/python -m scripts.backfill_bot_uptime --apply
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys

UNIT = "droptracker-core"
PATTERN = (r"Connected as DropTracker|Bot is not ready|Stopping droptracker-core|"
           r"droptracker-core\.service: (Main process exited|Failed|Watchdog timeout)")
DOWN = re.compile(r"systemd\[1\]: (Stopping|droptracker-core\.service: (Main process exited|Failed|Watchdog))")


def up_minutes(lines: list[str], start: int, end: int) -> tuple[set[int], list[float]]:
    """(epoch minutes in [start, end) that were up, outage lengths in seconds)."""
    down: set[int] = set()
    outages: list[float] = []
    since = None

    def close(a: float, b: float):
        outages.append(b - a)
        down.update(range(-(-int(a) // 60) if a % 60 else int(a) // 60, int(b) // 60))

    for line in lines:
        try:
            ts = float(line.split(" ", 1)[0])
        except ValueError:
            continue
        if "Bot is not ready" in line:
            down.add(int(ts) // 60)
        elif DOWN.search(line):
            since = since if since is not None else ts
        elif "Connected as DropTracker" in line and since is not None:
            close(since, ts)
            since = None
    if since is not None:
        close(since, end * 60)
    return set(range(start, end)) - down, outages


def journal(*args: str) -> list[str]:
    out = subprocess.run(["journalctl", "-u", UNIT, "--no-pager", "-q", "-o", "short-unix", *args],
                         capture_output=True, text=True, errors="replace", timeout=300, check=True)
    return out.stdout.splitlines()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    from services import bot_presence as bp

    conn = bp._conn()
    began = conn.get(bp.SINCE_KEY)
    if began is None:
        print("The bot has not started recording yet; nothing to join up with.")
        return 1
    head = subprocess.Popen(["journalctl", "-u", UNIT, "--no-pager", "-q", "-o", "short-unix"],
                            stdout=subprocess.PIPE, text=True, errors="replace")
    first = float(head.stdout.readline().split(" ", 1)[0])
    head.kill()
    start, end = int(first) // 60 + 1, int(began) // 60
    if start >= end:
        print("Recording already reaches back as far as the journal.")
        return 0
    up, outages = up_minutes(journal("-g", PATTERN, "--case-sensitive=yes"), start, end)
    print(f"{(end - start) / 1440:.1f} days ({end - start} minutes), {len(up)} up; "
          f"{len(outages)} outages, longest {max(outages, default=0):.0f}s, total {sum(outages):.0f}s")
    if not args.apply:
        print("Dry run. Re-run with --apply to write.")
        return 0
    pipe = conn.pipeline(transaction=False)
    for m in sorted(up):
        pipe.setbit(bp.day_key(m), m % 1440, 1)
        pipe.expire(bp.day_key(m), bp.DAY_TTL)
    pipe.set(bp.SINCE_KEY, start * 60)
    pipe.execute()
    print(f"Written; {bp.sync()} days saved to the database. Now: {bp.snapshot()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
