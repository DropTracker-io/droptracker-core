"""Send Wrapped to players as a Discord DM (through the outbox).

TEST MODE IS THE DEFAULT AND, UNTIL LAUNCH, THE ONLY MODE. Every DM goes to
the one staff account named by ``--to-user``: you receive each selected
player's DM exactly as that player would. The owner's standing instruction
(2026-12-16): until Wrapped is finalized, it goes only to him.

``--live`` sends each story to the person who claimed the account, and refuses
unless the year is public (``wrapped:public:{year}``, the same switch the site
reads). A live send is recorded per account and never repeated. The annual DM
goes out even to people who turned monthly recap DMs off (owner's call).

Dry run by default; ``--apply`` queues the DMs.

    # preview three players' DMs, delivered to staff user 2
    python -m scripts.deliver_wrapped --to-user 2 --player 6959 --player 3237 --apply

    # launch day (after the year is public)
    python -m scripts.deliver_wrapped --live --apply
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import bindparam, text  # noqa: E402

from db import Session  # noqa: E402

GOLD = 0xD4AF37


def _short(n: float) -> str:
    for size, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= size:
            return f"{n / size:.2f}".rstrip("0").rstrip(".") + suffix
    return f"{int(n):,}"


def build_message(payload: dict, site: str) -> dict:
    """The DM: a short card that sends them to the story. Pure, for tests."""
    year = payload["year"]
    subject = payload.get("subject") or {}
    pid = subject.get("id")
    name = subject.get("name") or "Adventurer"
    facts = payload.get("facts") or {}
    loot = facts.get("loot") or {}
    rank = facts.get("rank") or {}
    persona = facts.get("persona") or {}
    media = payload.get("media") or {}

    lines = [f"**{_short(loot.get('total') or 0)} GP** looted across "
             f"{int(loot.get('drops') or 0):,} drops."]
    if rank.get("top_percent") is not None:
        lines.append(f"Top {rank['top_percent']}% of DropTracker players.")
    if persona.get("title"):
        lines.append(f"This year you were **{persona['title']}**.")
    lines.append("Your full year in loot, luck and grind is ready.")

    story_url = f"{site.rstrip('/')}/wrapped/{year}/{pid}"
    embed = {
        "title": f"{name}, your {year} DropTracker Wrapped",
        "description": "\n".join(lines),
        "url": story_url,
        "color": GOLD,
    }
    gif = (media.get("gif") or {}).get("url")
    if gif:
        embed["image"] = {"url": gif}
    components = [{"label": "Open your Wrapped", "url": story_url}]
    video = (media.get("video") or {}).get("url")
    if video:
        components.append({"label": "Watch the video", "url": video})
    return {"embed": embed, "components": components}


def main(argv=None) -> int:
    from services import discord_outbox
    from services.wrapped import SCOPE_WRAPPED
    from utils.site_urls import WEBSITE_URL
    from web_api.common import _rc

    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--year", type=int, default=date.today().year)
    ap.add_argument("--to-user", type=int, default=None,
                    help="TEST MODE: staff user id who receives every DM")
    ap.add_argument("--live", action="store_true", help="send to each account's owner")
    ap.add_argument("--player", type=int, action="append", default=[])
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    if args.live == (args.to_user is not None):
        raise SystemExit("choose exactly one: --to-user USER_ID (test) or --live")
    conn = _rc()
    if args.live:
        public = (conn.get(f"wrapped:public:{args.year}") or b"") in (b"1", "1")
        if not public:
            raise SystemExit(f"refusing --live: Wrapped {args.year} is not public yet")

    s = Session()
    try:
        tester = None
        if args.to_user is not None:
            row = s.execute(text("SELECT discord_id, is_superadmin FROM users WHERE user_id = :u"),
                            {"u": args.to_user}).fetchone()
            if row is None or not row[1] or not row[0]:
                raise SystemExit(f"user {args.to_user} is not a staff account with a Discord id")
            tester = str(row[0])

        query = ("SELECT r.subject_id, r.payload, u.discord_id FROM recap_snapshots r "
                 "JOIN players p ON p.player_id = r.subject_id "
                 "LEFT JOIN users u ON u.user_id = p.user_id "
                 "WHERE r.scope = :scope AND r.period = :period")
        params = {"scope": SCOPE_WRAPPED, "period": str(args.year)}
        stmt = text(query)
        if args.player:
            stmt = text(query + " AND r.subject_id IN :ids").bindparams(
                bindparam("ids", expanding=True))
            params["ids"] = args.player
        rows = s.execute(stmt, params).fetchall()

        import json
        queued = skipped = 0
        for pid, blob, discord_id in rows:
            if args.limit and queued >= args.limit:
                break
            sent_key = f"wrapped:delivered:{args.year}:{int(pid)}"
            if args.live:
                if not discord_id:
                    skipped += 1
                    continue
                if conn.get(sent_key):
                    skipped += 1
                    continue
            to = tester if tester else str(discord_id)
            msg = build_message(json.loads(blob), WEBSITE_URL)
            print(f"  player {pid} -> discord {to}: {msg['embed']['title']}")
            if args.apply:
                discord_outbox.enqueue(s, channel_id=to, kind="dm", embed=msg["embed"],
                                       components=msg["components"], ref_type="wrapped",
                                       ref_id=int(pid), commit=True)
                if args.live:
                    conn.set(sent_key, "1", ex=400 * 86400)
            queued += 1
        mode = "LIVE" if args.live else f"TEST (all to user {args.to_user})"
        print(f"{mode}: {queued} DMs {'queued' if args.apply else 'would be queued'}, "
              f"{skipped} skipped")
    finally:
        s.rollback()
        s.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
