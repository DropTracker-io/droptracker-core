"""Re-send a group's notifications that were posted and then lost from Discord.

Built for ticket 528 (2026-11-14): the Hall of Fame orphan sweep deleted the
core bot's own notifications in a channel the group also used for its Hall of
Fame. The ``notification_queue`` rows are intact (status ``sent``), so the
repair is to hand them back to the sender: this sets the chosen rows to
``pending`` and the core bot posts them again on its next poll, to whatever
channel the group has configured NOW.

What it will not do:

* Rows that are not ``sent`` are left alone (pending/processing/failed rows
  have their own lifecycle).
* A ``drop`` row whose drop already has a ``notified`` record for the group is
  reported and skipped. The sender refuses such a drop as "already notified",
  so requeueing it would post nothing, and ``notified`` rows are kept on
  purpose (never purged). Resending one is a manual decision.
* It never touches points, event credit or the submission itself; those were
  settled when the submission was processed, not when the message was sent.

Fix the cause first (move the channel, or deploy the code fix), or the resends
are lost the same way.

Usage (from disc/, dry run by default):
    ./venv/bin/python -m scripts.requeue_group_notifications --group 431 \\
        --since "2026-11-11 13:39"
    ./venv/bin/python -m scripts.requeue_group_notifications --group 431 \\
        --since "2026-11-11 13:39" --until "2026-11-14 08:25" --apply
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text  # noqa: E402

STATEMENT_SECONDS = 15


def _parse_dt(value: str) -> datetime:
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    raise argparse.ArgumentTypeError(f"not a date/time: {value!r}")


def _screenshot_state(url) -> str:
    """'none', 'present', 'MISSING' or 'unchecked' for a row's image_url."""
    if not url:
        return "none"
    try:
        from utils import image_storage

        key = image_storage.key_from_url(url)
        if not key:
            return "unchecked"
        return "present" if image_storage.key_exists(key, use_cache=False) else "MISSING"
    except Exception as exc:  # a storage hiccup must not block the listing
        return f"unchecked ({type(exc).__name__})"


def _describe(ntype: str, data: dict) -> str:
    who = data.get("player_name") or "?"
    what = (
        data.get("quest_name") or data.get("item_name") or data.get("skills_text")
        or data.get("task_name") or data.get("pet_name") or data.get("npc_name") or ""
    )
    return f"{who}: {what}".strip()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--group", type=int, required=True)
    ap.add_argument("--since", type=_parse_dt, required=True, help="created_at >= this (server time)")
    ap.add_argument("--until", type=_parse_dt, default=None, help="created_at <= this (default: now)")
    ap.add_argument("--types", default="", help="comma-separated notification types (default: all)")
    ap.add_argument("--apply", action="store_true", help="write; without it nothing changes")
    args = ap.parse_args(argv)

    until = args.until or datetime.now()
    types = [t.strip() for t in args.types.split(",") if t.strip()]

    from db.models import Session

    s = Session()
    try:
        rows = [
            dict(r) for r in s.execute(
                text(
                    f"SET STATEMENT max_statement_time={STATEMENT_SECONDS} FOR "
                    "SELECT id, notification_type, player_id, status, created_at, data "
                    "FROM notification_queue "
                    "WHERE group_id = :gid AND created_at >= :since AND created_at <= :until "
                    "ORDER BY id"
                ),
                {"gid": args.group, "since": args.since, "until": until},
            ).mappings()
        ]

        requeue, skipped = [], []
        for row in rows:
            if types and row["notification_type"] not in types:
                continue
            try:
                data = json.loads(row["data"] or "{}")
            except ValueError:
                data = {}
            label = _describe(row["notification_type"], data)
            if row["status"] != "sent":
                skipped.append((row, label, f"status is {row['status']!r}, not 'sent'"))
                continue
            if row["notification_type"] == "drop" and data.get("drop_id"):
                guard = s.execute(
                    text(
                        f"SET STATEMENT max_statement_time={STATEMENT_SECONDS} FOR "
                        "SELECT id FROM notified WHERE drop_id = :d AND group_id = :g LIMIT 1"
                    ),
                    {"d": data["drop_id"], "g": args.group},
                ).first()
                if guard:
                    skipped.append((
                        row, label,
                        f"drop {data['drop_id']} has notified row {guard[0]}; the sender would skip it",
                    ))
                    continue
            requeue.append((row, label, _screenshot_state(data.get("image_url"))))

        print(f"group {args.group}, {args.since} .. {until}: {len(rows)} queue row(s)")
        print(f"\nto requeue ({len(requeue)}):")
        for row, label, shot in requeue:
            print(f"  {row['id']} {row['created_at']} {row['notification_type']:<10} {label}  [screenshot: {shot}]")
        print(f"\nskipped ({len(skipped)}):")
        for row, label, why in skipped:
            print(f"  {row['id']} {row['created_at']} {row['notification_type']:<10} {label}  -- {why}")

        if not args.apply:
            s.rollback()
            print("\ndry run: nothing changed (pass --apply to requeue)")
            return 0
        if not requeue:
            s.rollback()
            print("\nnothing to requeue")
            return 0

        ids = [row["id"] for row, _, _ in requeue]
        note = f"requeued {datetime.now():%Y-%m-%d %H:%M}: message lost from Discord"
        changed = 0
        for nid in ids:
            # status = 'sent' in the WHERE: a row the sender picked up in the
            # meantime is never yanked back.
            changed += s.execute(
                text(
                    "UPDATE notification_queue SET status = 'pending', processed_at = NULL, "
                    "error_message = :note WHERE id = :id AND status = 'sent'"
                ),
                {"id": nid, "note": note},
            ).rowcount
        s.commit()
        print(f"\nrequeued {changed} of {len(ids)} row(s); the core bot sends them on its next poll")
        return 0
    finally:
        s.close()


if __name__ == "__main__":
    sys.exit(main())
