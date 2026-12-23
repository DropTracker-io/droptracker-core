"""Backfill missing NPC art (``static/assets/img/npcdb/{npc_id}.png``).

For every ``npc_list`` row with no file on disk: the OSRS Wiki's picture for
the page (``utils.npc_images.fetch_npc_image``, which asks the wiki which
picture a page shows instead of guessing a file name), else a sibling row's
art (awakened boss -> parent, raid mode -> raid, Sepulchre floor ->
Sepulchre, "Leviathan" -> "The Leviathan").

The image server fetches art on a miss since ticket 610, so this is for
filling the gap in one go and for checking what the wiki gives us.

Usage:
    ./venv/bin/python -m scripts.backfill_npc_images                  # dry run: resolve, write nothing
    ./venv/bin/python -m scripts.backfill_npc_images --apply
    ./venv/bin/python -m scripts.backfill_npc_images --apply --ids 900006 15576
    ./venv/bin/python -m scripts.backfill_npc_images --apply --sheet /path/sheet.png

``--sheet`` draws everything this run saved onto one contact sheet, to check
by eye (the wiki's picture for a page is occasionally scenery or an item).
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import aiohttp  # noqa: E402

from db.models import NpcList, Session  # noqa: E402
from utils.npc_images import (  # noqa: E402
    WIKI_USER_AGENT,
    ensure_npc_images,
    npc_image_exists,
    npc_image_path,
    resolve_wiki_image,
)


def _targets(session, ids: list[int] | None) -> dict[int, str]:
    query = session.query(NpcList.npc_id, NpcList.npc_name)
    if ids:
        query = query.filter(NpcList.npc_id.in_(ids))
    return {
        int(i): n for i, n in query.all()
        if i is not None and n and not npc_image_exists(i)
    }


async def _dry_run(targets: dict[int, str], concurrency: int) -> None:
    sem = asyncio.Semaphore(concurrency)
    found = 0
    async with aiohttp.ClientSession(headers={"User-Agent": WIKI_USER_AGENT}) as http:
        async def one(npc_id, name):
            nonlocal found
            async with sem:
                try:
                    url = await resolve_wiki_image(name, http)
                except Exception as exc:  # noqa: BLE001
                    url = f"(wiki error: {exc})"
            if url and url.startswith("http"):
                found += 1
            print(f"  {npc_id} {name!r}: {url or '-'}")

        await asyncio.gather(*(one(i, n) for i, n in sorted(targets.items())))
    print(f"wiki art found for {found} of {len(targets)}; the rest would try a sibling's art")


def _contact_sheet(entries: list[tuple[int, str, str]], path: str) -> None:
    from PIL import Image, ImageDraw

    cell, cols = 160, 8
    rows = max(1, (len(entries) + cols - 1) // cols)
    sheet = Image.new("RGBA", (cell * cols, (cell + 28) * rows), (54, 57, 63, 255))
    draw = ImageDraw.Draw(sheet)
    for index, (npc_id, name, how) in enumerate(entries):
        x, y = (index % cols) * cell, (index // cols) * (cell + 28)
        with Image.open(npc_image_path(npc_id)) as im:
            im = im.convert("RGBA")
            im.thumbnail((cell - 10, cell - 10))
            sheet.paste(im, (x + 5, y + 5), im)
        draw.text((x + 4, y + cell - 4), f"{npc_id} {how}", fill=(255, 255, 255, 255))
        draw.text((x + 4, y + cell + 10), name[:24], fill=(200, 200, 200, 255))
    sheet.save(path)
    print(f"contact sheet: {path}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="save art (default: dry run)")
    ap.add_argument("--ids", type=int, nargs="*", help="only these npc ids")
    ap.add_argument("--concurrency", type=int, default=3, help="wiki requests in flight")
    ap.add_argument("--sheet", help="write a contact sheet of the art saved by this run")
    args = ap.parse_args()

    session = Session()
    try:
        targets = _targets(session, args.ids)
        print(f"NPC rows without art: {len(targets)}")
        if not targets:
            return
        if not args.apply:
            asyncio.run(_dry_run(targets, args.concurrency))
            return
        result = asyncio.run(ensure_npc_images(targets.items(), session, args.concurrency))
        for bucket in ("fetched", "fallback", "missing", "unavailable"):
            ids = result[bucket]
            print(f"{bucket}: {len(ids)}")
            if bucket in ("missing", "unavailable"):
                for npc_id in sorted(ids):
                    print(f"  {npc_id} {targets[npc_id]!r}")
        if args.sheet:
            saved = [(i, targets[i], "wiki") for i in sorted(result["fetched"])]
            saved += [(i, targets[i], "sibling") for i in sorted(result["fallback"])]
            if saved:
                _contact_sheet(saved, args.sheet)
    finally:
        session.rollback()
        session.close()


if __name__ == "__main__":
    main()
