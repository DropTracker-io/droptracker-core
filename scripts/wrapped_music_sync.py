"""Prepare the Wrapped soundtracks and put them in storage.

For each track in services/wrapped_music.TRACKS: fetch the in-game recording
from the OSRS Wiki (cached in --src, one polite request each, skipped when
the file is already there), volume-match it (EBU R128, -18 LUFS) so tracks
compare fairly and sit under the story at the same level, encode AAC
(plays in every browser), and upload to ``dt_img/wrapped/music/{slug}.m4a``.

    python -m scripts.wrapped_music_sync --src /home/debian/wrapped-music          # dry run
    python -m scripts.wrapped_music_sync --src /home/debian/wrapped-music --apply
"""
from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import wrapped_music as wmu  # noqa: E402

WIKI = "https://oldschool.runescape.wiki/w/Special:FilePath/"
UA = "DropTracker-wrapped-music/1.0"


def fetch(src: str, slug: str) -> str:
    path = os.path.join(src, wmu.wiki_file(slug))
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    req = urllib.request.Request(WIKI + wmu.wiki_file(slug), headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r, open(path, "wb") as fh:
        fh.write(r.read())
    time.sleep(2)
    return path


def encode_command(src_path: str, out_path: str) -> list[str]:
    return ["ffmpeg", "-y", "-loglevel", "error", "-i", src_path,
            "-af", "loudnorm=I=-18:TP=-1.5:LRA=11", "-ar", "44100",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out_path]


async def main_async(args) -> int:
    from utils.b2_storage import object_exists, upload_object

    os.makedirs(args.src, exist_ok=True)
    out_dir = os.path.join(args.src, "encoded")
    os.makedirs(out_dir, exist_ok=True)
    for slug, name, _mood in wmu.TRACKS:
        key = wmu.object_key(slug)
        if not args.force and await object_exists(key):
            print(f"  {name}: already stored")
            continue
        src_path = fetch(args.src, slug)
        out = os.path.join(out_dir, f"{slug}.{wmu.MUSIC_EXT}")
        subprocess.run(encode_command(src_path, out), check=True)
        if args.apply:
            await upload_object(out, key, content_type="audio/mp4")
            print(f"  {name}: uploaded {key} ({os.path.getsize(out) // 1024} KB)")
        else:
            print(f"  {name}: encoded {out} (dry run, not uploaded)")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--src", required=True, help="folder for the downloaded recordings")
    ap.add_argument("--force", action="store_true", help="re-encode and re-upload stored tracks")
    ap.add_argument("--apply", action="store_true")
    return asyncio.run(main_async(ap.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
