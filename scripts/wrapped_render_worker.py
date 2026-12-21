"""Wrapped render worker: makes the GIF teasers and videos.

Runs anywhere with Chrome (or Chromium/Edge), ffmpeg and Python 3.10+ with
``websockets``. Meant for the owner's PC (GPU), and also runs on the prod box
for GIFs. It pulls jobs from the intake API, renders them with
``wrapped_capture.py`` and uploads straight to storage; see
``services/wrapped_media.py`` for the queue.

Install on another machine: copy this file and ``services/wrapped_capture.py``
into one folder, then ``pip install websockets``. Nothing else from the repo is
needed.

    set WRAPPED_RENDER_TOKEN=...          (same value as on the server)
    python wrapped_render_worker.py --kinds video,gif --gpu ^
        --encoder h264_nvenc --music-dir "C:\\osrs-music"

Music: a clan's job carries the track its leaders picked as ``track_url``
(downloaded once into ``<music-dir>/_downloaded``; no URL = silence). For a
player's story the server suggests one OSRS track (by persona); the worker
plays ``<music-dir>/<track>.(ogg|mp3|m4a|flac|wav)`` when it has it, otherwise
"Scape Main", otherwise the first track in the folder, otherwise silence. The
tracks are not in the repo.

Flags worth knowing: ``--once`` renders one job and exits, ``--keep DIR`` keeps
a local copy of every file made. There is no dry run: a claim takes a lease.
To look at the queue without taking anything, ``GET /wrapped/render/status``.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import shutil
import socket
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))
_UA = "DropTracker-WrappedRenderer/1"
_AUDIO_EXTS = (".ogg", ".mp3", ".m4a", ".flac", ".wav", ".opus")


def load_capture():
    """wrapped_capture.py from beside this file (a copied install) or from
    the repo's services/ (a checkout)."""
    for path in (os.path.join(_HERE, "wrapped_capture.py"),
                 os.path.join(os.path.dirname(_HERE), "services", "wrapped_capture.py")):
        if os.path.exists(path):
            spec = importlib.util.spec_from_file_location("wrapped_capture", path)
            mod = importlib.util.module_from_spec(spec)
            sys.modules["wrapped_capture"] = mod  # dataclasses need it registered
            spec.loader.exec_module(mod)
            return mod
    raise SystemExit("wrapped_capture.py not found next to this script or in ../services")


def find_track(music_dir: str | None, track: str | None) -> str | None:
    if not music_dir or not os.path.isdir(music_dir):
        return None
    files = sorted(f for f in os.listdir(music_dir) if f.lower().endswith(_AUDIO_EXTS))
    by_stem = {os.path.splitext(f)[0].lower(): f for f in files}
    for name in (track, "Scape Main"):
        if name and name.lower() in by_stem:
            return os.path.join(music_dir, by_stem[name.lower()])
    return os.path.join(music_dir, files[0]) if files else None


def fetch_track(job: dict, music_dir: str | None) -> str | None:
    """A clan job names its track by URL (or none, meaning silence): download
    it once into a cache next to the music folder. A player job has no URL
    and uses the music folder as before."""
    if "track_url" not in job:
        return find_track(music_dir, job.get("track"))
    url = job.get("track_url")
    if not url:
        return None
    cache = os.path.join(music_dir or tempfile.gettempdir(), "_downloaded")
    os.makedirs(cache, exist_ok=True)
    name = os.path.basename(urllib.parse.urlparse(url).path) or "track.m4a"
    path = os.path.join(cache, name)
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        req = urllib.request.Request(url, headers={"User-Agent": _UA})
        with urllib.request.urlopen(req, timeout=120) as r, open(path + ".part", "wb") as fh:
            shutil.copyfileobj(r, fh)
        os.replace(path + ".part", path)
    return path


class Api:
    def __init__(self, base: str, token: str):
        self.base = base.rstrip("/")
        self.token = token

    def call(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body or {}).encode()
        req = urllib.request.Request(self.base + path, data=data if method != "GET" else None,
                                     method=method, headers={
                                         "X-Wrapped-Render-Token": self.token,
                                         "Content-Type": "application/json",
                                         "User-Agent": _UA})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, {"error": raw[:200].decode(errors="replace")}


def upload(url: str, path: str, content_type: str) -> None:
    with open(path, "rb") as fh:
        data = fh.read()
    # The upload link is signed with this exact Content-Type.
    req = urllib.request.Request(url, data=data, method="PUT",
                                 headers={"Content-Type": content_type, "User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=600) as r:
        if r.status >= 300:
            raise RuntimeError(f"upload failed: HTTP {r.status}")


def run_job(job: dict, args, capture) -> dict:
    kind = job["kind"]
    ext = "gif" if kind == "gif" else "mp4"
    workdir = tempfile.mkdtemp(prefix="wrapped-out-")
    out = os.path.join(workdir, f"{job['player_id']}-{job['year']}.{ext}")
    music = fetch_track(job, args.music_dir) if kind == "video" else None
    started = time.monotonic()

    def progress(n, total):
        print(f"    {n}/{total} frames ({time.monotonic() - started:.0f}s)", flush=True)

    try:
        result = asyncio.run(capture.render(
            job["capture_url"], kind, out, music=music, chrome=args.chrome, gpu=args.gpu,
            encoder=args.encoder if kind == "video" else "libx264", ffmpeg=args.ffmpeg,
            progress=progress, lanes=getattr(args, "lanes", 1)))
        if args.keep:
            os.makedirs(args.keep, exist_ok=True)
            shutil.copy(out, os.path.join(args.keep, os.path.basename(out)))
        upload(job["upload_url"], out, job["content_type"])
        result["music"] = os.path.basename(music) if music else None
        return result
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Render Wrapped GIFs and videos.")
    ap.add_argument("--api", default=os.environ.get("WRAPPED_RENDER_API", "https://api.droptracker.io"))
    ap.add_argument("--token", default=os.environ.get("WRAPPED_RENDER_TOKEN", ""))
    ap.add_argument("--kinds", default="video,gif", help="comma list, in priority order")
    ap.add_argument("--worker", default=socket.gethostname())
    ap.add_argument("--music-dir", default=os.environ.get("WRAPPED_MUSIC_DIR"))
    ap.add_argument("--chrome", default=None, help="browser binary (auto-detected)")
    ap.add_argument("--gpu", action="store_true", help="let the browser use the GPU")
    ap.add_argument("--encoder", default="libx264", choices=("libx264", "h264_nvenc"))
    ap.add_argument("--ffmpeg", default="ffmpeg")
    ap.add_argument("--lanes", type=int, default=int(os.environ.get("WRAPPED_CAPTURE_LANES", "1")),
                    help="browsers capturing one job side by side (same frames; animated GIFs aside, "
                         "3.7x faster at 4 on an 8-core PC)")
    ap.add_argument("--poll", type=float, default=30.0, help="seconds between empty polls")
    ap.add_argument("--once", action="store_true", help="one job (or none), then exit")
    ap.add_argument("--keep", default=None, help="also keep every file made in this folder")
    args = ap.parse_args(argv)
    if not args.token:
        raise SystemExit("set WRAPPED_RENDER_TOKEN (or pass --token)")
    if shutil.which(args.ffmpeg) is None and not os.path.exists(args.ffmpeg):
        raise SystemExit(f"ffmpeg not found ({args.ffmpeg})")

    capture = load_capture()
    api = Api(args.api, args.token)
    kinds = [k.strip() for k in args.kinds.split(",") if k.strip()]
    print(f"wrapped renderer '{args.worker}' -> {args.api} kinds={kinds} gpu={args.gpu}")

    while True:
        code, job = api.call("POST", "/wrapped/render/claim", {"kinds": kinds, "worker": args.worker})
        if code == 204:
            if args.once:
                print("nothing to render")
                return 0
            time.sleep(args.poll)
            continue
        if code != 200:
            print(f"claim failed: HTTP {code} {job}")
            if args.once:
                return 1
            time.sleep(max(args.poll, 60))
            continue

        jid = job["job_id"]
        print(f"  {jid}: rendering (attempt {job.get('attempt')}, track {job.get('track')})", flush=True)
        try:
            result = run_job(job, args, capture)
        except Exception as exc:  # report it, keep the loop alive
            traceback.print_exc()
            api.call("POST", f"/wrapped/render/jobs/{jid}/fail",
                     {"worker": args.worker, "error": f"{type(exc).__name__}: {exc}"[:480]})
        else:
            code, resp = api.call("POST", f"/wrapped/render/jobs/{jid}/complete",
                                  {"worker": args.worker, "object_key": job["object_key"],
                                   "meta": result})
            print(f"  {jid}: {result['seconds']}s, {result['bytes'] / 1e6:.1f} MB in "
                  f"{result['total_s']}s -> HTTP {code} {resp}", flush=True)
        if args.once:
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
