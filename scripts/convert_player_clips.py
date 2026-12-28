#!/usr/bin/env python3
"""Prepares player clips for the website's viewer, when their owner opens one.

Run by droptracker-player-clips.path whenever ``queue/`` has something in it.
The work happens on the dev box (~/replay-lab there), which has the game's
files; this moves the files and writes down how it went. The result holds no
other players' names or chat, unless the request is called ``{clip id}.group``:
that one is for a video in the clan's own Discord (``db/clip_videos.py``). The layout is
described in ``db/player_clips.py``; this file imports nothing from the app.

A prepared clip that nobody has opened for ``KEEP_DAYS`` is deleted. The
recording stays, so opening it again prepares it again.
"""
import gzip
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else "/store/droptracker/disc/data/player_clips")
KEEP_DAYS = 7
KEEP_BYTES = 5 * 1024 ** 3
#: .group files are deleted once posted; this is for ones left behind.
KEEP_GROUP_DAYS = 1
ID = re.compile(r"(\d{14}-[0-9a-f]{8})(\.group)?")
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "dtdev"]


class Unreachable(Exception):
    """Not the clip's fault, so worth another try later."""


def dev(command, **kwargs):
    try:
        return subprocess.run(SSH + [command], capture_output=True, timeout=300, **kwargs)
    except subprocess.TimeoutExpired:
        raise Unreachable("it took too long") from None


def convert(clip_id, source, group=False):
    """Returns the clip's first moment in ms, and the playable file."""
    names = "GROUP_CLIP=1 " if group else ""
    if dev(f"cat > replay-lab/in/{clip_id}.json.gz", input=source.read_bytes()).returncode:
        raise Unreachable("the converter could not be reached")
    try:
        out = dev(f"{names}replay-lab/bake.sh in/{clip_id}.json.gz in/{clip_id}.bundle")
        log = out.stdout.decode(errors="replace")
        done = re.search(r"^clip .* from (\d+) ms.*$", log, re.M)
        if out.returncode == 255:  # ssh itself
            raise Unreachable("the converter could not be reached")
        if out.returncode or not done:
            print(clip_id, log[-3000:], flush=True)
            raise ValueError("the converter could not read it")
        bundle = dev(f"cat replay-lab/in/{clip_id}.bundle.gz")
        if bundle.returncode or bundle.stdout[:2] != b"\x1f\x8b":
            raise Unreachable("the finished clip could not be fetched")
        print(clip_id, done.group(0), flush=True)
        return int(done.group(1)), bundle.stdout
    finally:
        try:
            dev(f"rm -f replay-lab/in/{clip_id}.*")
        except Unreachable:
            pass


def moments(source):
    """The clip's own list, ``[type, name, guid, ms]`` each: the start of the file."""
    try:
        with gzip.open(source) as f:
            text = f.read(200_000).decode("utf-8", "ignore")
        found = json.JSONDecoder().raw_decode(text, text.index('"moments":') + len('"moments":'))[0]
        return found[:20]
    except (OSError, EOFError, ValueError):
        return []


def write(path, data):
    part = path.with_name(path.name + ".part")
    part.write_bytes(data)
    part.replace(path)


def handle(entry):
    clip_id = entry.name
    player = entry.read_text().strip()
    asked = ID.fullmatch(entry.name)
    if not asked or not re.fullmatch(r"-?\d{1,12}", player):
        return
    folder = ROOT / player
    source = folder / f"{asked[1]}.json.gz"
    if not source.is_file():
        return  # Deleted while it waited.
    try:
        start, bundle = convert(clip_id, source, group=bool(asked[2]))
        said = {"from": start, "moments": moments(source)}
    except Unreachable as e:
        said, bundle = {"error": str(e), "retry": True}, None
    except ValueError as e:
        said, bundle = {"error": str(e)}, None
    if not source.is_file():
        return
    if bundle:
        write(folder / f"{clip_id}.bundle.gz", bundle)
    write(folder / f"{clip_id}.json", json.dumps(said).encode())


def prune(now):
    found = []
    for pattern in ("*/*.bundle.gz", "*/*.mp4"):
        for path in ROOT.glob(pattern):
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            found.append((stat.st_mtime, stat.st_size, path))
    total = 0
    for watched, size, path in sorted(found, reverse=True):
        total += size
        days = KEEP_GROUP_DAYS if ".group." in path.name else KEEP_DAYS
        if now - watched > days * 86400 or total > KEEP_BYTES:
            path.unlink(missing_ok=True)
            if path.name.endswith(".bundle.gz"):
                path.with_name(path.name.replace(".bundle.gz", ".json")).unlink(missing_ok=True)


def main():
    # Oldest request first, and clips queued meanwhile are taken along.
    while entries := sorted((ROOT / "queue").iterdir(), key=lambda p: p.stat().st_mtime):
        entry = entries[0]
        try:
            handle(entry)
        except Exception as e:
            print(f"{entry.name}: {type(e).__name__}: {e}", flush=True)
        # Always, or the path unit would start this again and again.
        entry.unlink(missing_ok=True)
    prune(time.time())


if __name__ == "__main__":
    os.umask(0o022)
    sys.exit(main())
